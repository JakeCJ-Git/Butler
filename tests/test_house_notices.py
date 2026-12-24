"""Notices for the whole house, sent once to one WhatsApp group, as the owner decided on 2026-12-23.

Washing done: at once, after 10 and after 30 minutes unless somebody took it. A battery below 10 %. Everybody more than
5 km from home with devices still on: a question. Home Assistant gone: try to restart it, and tell only if that failed.
Written by the reviewer. The builder may not change this file.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from typing import Any

import tests.test_notices_family as first
from butler.ha_client import HAConnectionError
from tests.test_notices_family import _at

_GROUP = "120363000000000001@g.us"
_PHASE, _DOOR, _DRYER = "sensor.washer_phase", "binary_sensor.washer_door", "sensor.dryer_mode"
_POWER, _ROOM = "binary_sensor.washer_power", "binary_sensor.laundry_room_occupancy"
_WASHER = {
    "id": "washer",
    "name": "洗衣机",
    "done_entity": _PHASE,
    "done_state": "Finished",
    "taken_when": [{"entity_id": _DOOR, "state": "on"}, {"entity_id": _DRYER, "state": "Running"}, {"entity_id": _PHASE, "state": "Detecting"}],
    "again_minutes": [10, 30],
}
_HOME = (3.1000, 101.6000)


class TestHouseNotices(unittest.TestCase):
    _service_ = first.TestNoticesFamily._service
    _restart_service = first.TestNoticesFamily._restart_service
    _minutes = first.TestNoticesFamily._minutes

    def setUp(self) -> None:
        first.TestNoticesFamily.setUp(self)  # type: ignore[arg-type]
        self.clock.now = _at(23, 13)

    def _service(self, *kinds: str, **more: Any) -> Any:
        svc = self._service_(**more)
        for kind in kinds:
            self.notice_store.set_house_notice(kind, True)
        self.notice_store.house_group = _GROUP
        return svc

    def _set(self, entity: str, value: str, **attributes: Any) -> None:
        old = self.ha.states.get(entity, {})
        moved = self.clock.now.isoformat()
        self.ha.states[entity] = {
            "entity_id": entity,
            "state": value,
            "attributes": {**old.get("attributes", {}), **attributes},
            "last_changed": moved if old.get("state") != value else old["last_changed"],
            "last_updated": moved,
        }
        if old.get("state") != value:
            self.ha.past.setdefault(entity, []).append(self.ha.states[entity])

    def _texts(self) -> list[str]:
        self.assertEqual({chat for chat, _ in self.waha.sent} - {_GROUP}, set())
        return [text for _, text in self.waha.sent]

    # the washing machine; this one goes off line five minutes after it is done, with the door still shut

    def _washing(self) -> Any:
        svc = self._service("appliance_done")
        self.notice_store.appliances = [_WASHER]
        self._set(_PHASE, "Final spin")
        self._set(_DOOR, "off")
        self._set(_DRYER, "Not running")
        self._minutes(svc, 7)
        self.assertEqual(self.waha.sent, [])
        self._set(_PHASE, "Finished")
        svc.tick()
        return svc

    def test_washing_is_told_three_times_and_no_more(self) -> None:
        svc = self._washing()
        self.assertEqual(len(self._texts()), 1)
        self.assertIn("洗衣机", self._texts()[0])
        self._minutes(svc, 2)
        self._set(_PHASE, "Standby")
        self._minutes(svc, 3)
        for entity in (_PHASE, _DOOR, _DRYER):
            self._set(entity, "unavailable")
        self._minutes(svc, 4)
        self.assertEqual(len(self._texts()), 1)
        self._minutes(svc, 1)
        self.assertEqual(len(self._texts()), 2)
        self._minutes(svc, 19)
        self.assertEqual(len(self._texts()), 2)
        self._minutes(svc, 1)
        self.assertEqual(len(self._texts()), 3)
        self._minutes(svc, 300)
        self.assertEqual(len(self._texts()), 3)

    def test_no_more_words_once_it_was_taken(self) -> None:
        for entity, state in ((_DOOR, "on"), (_DRYER, "Running"), (_PHASE, "Detecting")):
            with self.subTest(entity=entity):
                first.TestNoticesFamily.setUp(self)  # type: ignore[arg-type]
                self.clock.now = _at(23, 13)
                svc = self._washing()
                self._minutes(svc, 4)
                self._set(entity, state)
                self._minutes(svc, 60)
                self.assertEqual(len(self._texts()), 1)

    def _taken(self, *steps: tuple[float, str, str], signals: tuple[dict[str, Any], ...] = ()) -> int:
        """How many words were said when this happened so many minutes after the end."""
        first.TestNoticesFamily.setUp(self)  # type: ignore[arg-type]
        self.clock.now = _at(23, 13)
        svc = self._washing()
        self.notice_store.appliances = [{**_WASHER, "taken_when": [*_WASHER["taken_when"], *signals]}]
        for minutes, entity, state in sorted(steps):
            due = _at(23, 13) + timedelta(minutes=7 + minutes)
            while self.clock.now + timedelta(minutes=1) <= due:
                self._minutes(svc, 1)
            rest, self.clock.now = self.clock.now, due
            self._set(entity, state)
            self.clock.now = rest
        self._minutes(svc, 60)
        return len(self._texts())

    def test_a_door_that_was_open_between_two_looks(self) -> None:
        self.assertEqual(self._taken((2.2, _DOOR, "on"), (2.7, _DOOR, "off")), 1)

    def test_a_door_opened_just_before_the_machine_went_off_line(self) -> None:
        self.assertEqual(self._taken((4.2, _DOOR, "on"), (4.7, _DOOR, "unavailable")), 1)

    def test_a_door_that_always_says_open_at_the_end_is_no_sign(self) -> None:
        # the dryer: open with the end, off line, and open again when the machine comes back
        self.assertEqual(self._taken((0, _DOOR, "on"), (4.8, _DOOR, "unavailable"), (6.5, _DOOR, "on")), 3)

    def test_the_machine_is_switched_on_again(self) -> None:
        power = ({"entity_id": _POWER, "state": "on"},)
        steps = ((0, _POWER, "on"), (2, _POWER, "off"), (4.8, _POWER, "unavailable"))
        self.assertEqual(self._taken(*steps, signals=power), 3)
        self.assertEqual(self._taken(*steps, (6.5, _POWER, "on"), signals=power), 1)
        self.assertEqual(self._taken((0, _POWER, "on"), (1, _POWER, "unavailable"), (1.5, _POWER, "on"), signals=power), 3)

    def test_somebody_stayed_in_the_laundry_room(self) -> None:
        room = ({"entity_id": _ROOM, "state": "on", "minutes": 2},)
        self.assertEqual(self._taken((6, _ROOM, "on"), (13.4, _ROOM, "off"), signals=room), 1)
        self.assertEqual(self._taken((3, _ROOM, "on"), (4.8, _ROOM, "off"), (6, _ROOM, "on"), (7.8, _ROOM, "off"), signals=room), 3)
        self.assertEqual(self._taken((12, _ROOM, "on"), (15, _ROOM, "off"), signals=room), 2)
        self.assertEqual(self._taken((-5, _ROOM, "on"), (1, _ROOM, "off"), signals=room), 3)
        self.assertEqual(self._taken((-5, _ROOM, "on"), (3, _ROOM, "off"), signals=room), 1)

    def test_the_history_cannot_be_read(self) -> None:
        svc = self._washing()
        self.ha.get_history = lambda *a: (_ for _ in ()).throw(HAConnectionError("gone"))  # type: ignore[method-assign]
        self._minutes(svc, 1)
        self._set(_DOOR, "on")
        self._minutes(svc, 11)
        self.assertEqual(len(self._texts()), 2)
        del self.ha.get_history
        self._minutes(svc, 60)
        self.assertEqual(len(self._texts()), 2)

    def test_a_dryer_that_was_running_before_took_nothing(self) -> None:
        svc = self._service("appliance_done")
        self.notice_store.appliances = [_WASHER]
        self._set(_PHASE, "Rinsing")
        self._set(_DOOR, "off")
        self._set(_DRYER, "Running")
        self._minutes(svc, 30)
        self._set(_PHASE, "Finished")
        self._minutes(svc, 45)
        self.assertEqual(len(self._texts()), 3)

    def test_the_next_wash_is_told_again(self) -> None:
        svc = self._washing()
        self._minutes(svc, 2)
        self._set(_PHASE, "Detecting")
        self._minutes(svc, 90)
        self._set(_PHASE, "Finished")
        self._minutes(svc, 40)
        self.assertEqual(len(self._texts()), 1 + 3)

    def test_a_wash_that_ended_while_the_butler_was_off(self) -> None:
        svc = self._washing()
        self._minutes(svc, 3)
        svc = self._restart_service()
        self._minutes(svc, 40)
        self.assertEqual(len(self._texts()), 3)
        self.waha.sent.clear()
        self._set(_PHASE, "Rinsing")
        svc.tick()
        self._set(_PHASE, "Finished")
        self.clock.advance(hours=5)
        svc = self._restart_service()
        self._minutes(svc, 40)
        self.assertEqual(self._texts(), [])

    def test_losing_the_line_during_a_wash_is_no_end(self) -> None:
        svc = self._service("appliance_done")
        self.notice_store.appliances = [_WASHER]
        self._set(_PHASE, "Washing")
        svc.tick()
        self._set(_PHASE, "unavailable")
        self._minutes(svc, 5)
        self._set(_PHASE, "Washing")
        self._minutes(svc, 5)
        self.assertEqual(self._texts(), [])

    def test_somebody_answers_the_notice(self) -> None:
        svc = self._washing()
        self.assertFalse(svc.acknowledge(_GROUP, "wamid_999"))
        self.assertFalse(svc.acknowledge("another@g.us", "wamid_1"))
        self.assertTrue(svc.acknowledge(_GROUP, "wamid_1"))
        self._minutes(svc, 60)
        self.assertEqual(len(self._texts()), 1)

    # batteries

    def test_a_battery_below_ten(self) -> None:
        svc = self._service("low_battery")
        self.notice_store.battery_low_pct, self.notice_store.battery_ok_pct = 9, 20
        self.notice_store.battery_entities = "all"
        for entity, name, value in (("sensor.lock_battery", "大门锁 电量", "10"), ("sensor.my_phone_battery_level", "My Phone Battery level", "3"), ("sensor.th_battery", "温湿度计 电量", "80")):
            self._set(entity, value, device_class="battery", friendly_name=name, unit_of_measurement="%")
        self._set("sensor.lock_signal", "4", friendly_name="信号", unit_of_measurement="%")
        self._set("device_tracker.my_phone", "home", source_type="gps")
        self._minutes(svc, 5)
        self.assertEqual(self._texts(), [])
        self._set("sensor.lock_battery", "9")
        self._minutes(svc, 600)
        self.assertEqual(len(self._texts()), 1)
        self.assertIn("大门锁", self._texts()[0])
        self.assertIn("9", self._texts()[0])
        self._set("sensor.new_sensor_battery", "5", device_class="battery", friendly_name="新传感器 电量", unit_of_measurement="%")
        self._minutes(svc, 2)
        self.assertEqual(len(self._texts()), 2)
        self.assertIn("新传感器", self._texts()[1])

    # everybody far away

    def _away(self) -> Any:
        svc = self._service("left_home_devices_on")
        self.notice_store.away_km = 5
        self._set("zone.home", "0", latitude=_HOME[0], longitude=_HOME[1])
        for pid, entity in (("p_owner", "person.owner"), ("p_mei", "person.mei"), ("p_hua", "person.hua")):
            self.loc_store.set(pid, entity, pid == "p_owner")  # two of them do not show the family where they are
            self._set(entity, "home", latitude=_HOME[0], longitude=_HOME[1])
        self._set("light.living", "on")
        self._set("climate.living", "cool")
        self._set("light.kitchen", "off")
        svc.known_devices = lambda: [
            {"entity_id": "light.living", "name": "客厅灯"},
            {"entity_id": "climate.living", "name": "客厅冷气"},
            {"entity_id": "light.kitchen", "name": "厨房灯"},
        ]
        svc.tick()
        return svc

    def _go(self, entity: str, km: float) -> None:
        """North of home; one degree of latitude is 111.2 km."""
        self._set(entity, "home" if km < 0.1 else "not_home", latitude=_HOME[0] + km / 111.2, longitude=_HOME[1])

    def test_everybody_is_more_than_five_kilometres_away(self) -> None:
        svc = self._away()
        self._go("person.owner", 30)
        self._go("person.mei", 12)
        self._go("person.hua", 4.8)
        self._minutes(svc, 120)
        self.assertEqual(self._texts(), [])
        self._go("person.hua", 5.2)
        self._minutes(svc, 1)
        self.assertEqual(len(self._texts()), 1)
        text = self._texts()[0]
        self.assertTrue("客厅灯" in text and "客厅冷气" in text and "厨房灯" not in text and "？" in text, text)
        for secret in ("阿美", "阿华", "5.2", "12"):  # nobody is told where the others are
            self.assertNotIn(secret, text)
        self._go("person.hua", 4.9)
        self._minutes(svc, 5)
        self._go("person.hua", 6)
        self._minutes(svc, 60)
        self.assertEqual(len(self._texts()), 1)
        self._go("person.hua", 0)
        self._minutes(svc, 5)
        self._go("person.hua", 9)
        self._minutes(svc, 5)
        self.assertEqual(len(self._texts()), 2)

    def test_a_person_whose_place_is_unknown_may_be_at_home(self) -> None:
        svc = self._away()
        self._go("person.owner", 30)
        self._go("person.mei", 12)
        self.ha.states["person.hua"] = {"entity_id": "person.hua", "state": "unknown", "attributes": {}, "last_changed": self.clock.now.isoformat()}
        self._minutes(svc, 60)
        self.assertEqual(self._texts(), [])

    def test_nothing_is_on(self) -> None:
        svc = self._away()
        self._set("light.living", "off")
        self._set("climate.living", "off")
        for person in ("person.owner", "person.mei", "person.hua"):
            self._go(person, 20)
        self._minutes(svc, 30)
        self.assertEqual(self._texts(), [])

    def test_which_devices_the_question_was_about(self) -> None:
        svc = self._away()
        for person in ("person.owner", "person.mei", "person.hua"):
            self._go(person, 20)
        self._minutes(svc, 1)
        self.assertEqual([d["entity_id"] for d in svc.asked_about(_GROUP, "wamid_1")], ["light.living", "climate.living"])
        self.assertEqual(svc.asked_about(_GROUP, "wamid_7"), [])
        self.assertEqual(svc.asked_about("another@g.us", "wamid_1"), [])
        svc = self._restart_service()
        self.assertEqual(len(svc.asked_about(_GROUP, "wamid_1")), 2)

    # Home Assistant

    def _line(self, alive: bool, works: bool) -> Any:
        svc = self._service("ha_unreachable")
        self.notice_store.ha_down_minutes = 5
        self.restarts: list[datetime] = []

        def restart() -> bool:
            self.restarts.append(self.clock.now)
            return works

        svc.restart_home_assistant, svc.supervisor_alive = restart, lambda: alive
        svc.tick()
        self.ha.down = True
        return svc

    def test_a_restart_that_helps_is_not_worth_a_message(self) -> None:
        svc = self._line(alive=False, works=True)
        self._minutes(svc, 7)
        self.assertEqual(len(self.restarts), 1)
        self.ha.down = False
        self._minutes(svc, 60)
        self.assertEqual((self._texts(), len(self.restarts)), ([], 1))

    def test_a_restart_that_does_not_help(self) -> None:
        svc = self._line(alive=False, works=True)
        self._minutes(svc, 9)
        self.assertEqual((self._texts(), len(self.restarts)), ([], 1))
        self._minutes(svc, 3)
        self.assertEqual(len(self._texts()), 1)
        self.assertIn("重启", self._texts()[0])
        self._minutes(svc, 300)
        self.assertEqual((len(self._texts()), len(self.restarts)), (1, 1))
        self.ha.down = False
        self._minutes(svc, 2)
        self.assertEqual(len(self._texts()), 2)

    def test_a_restart_that_could_not_be_done_is_told_at_once(self) -> None:
        svc = self._line(alive=False, works=False)
        self._minutes(svc, 7)
        self.assertEqual((len(self._texts()), len(self.restarts)), (1, 1))

    def test_an_update_is_not_cut_off(self) -> None:
        """Home Assistant's own supervisor still answers: it restarts or updates it itself, so hands off."""
        svc = self._line(alive=True, works=True)
        self._minutes(svc, 9)
        self.assertEqual((self._texts(), self.restarts), ([], []))
        self._minutes(svc, 3)
        self.assertEqual((len(self._texts()), self.restarts), (1, []))

    def test_no_second_restart_after_the_butler_itself_started_again(self) -> None:
        svc = self._line(alive=False, works=True)
        self._minutes(svc, 6)
        restart, alive = svc.restart_home_assistant, svc.supervisor_alive
        svc = self._restart_service()
        svc.restart_home_assistant, svc.supervisor_alive = restart, alive
        self._minutes(svc, 60)
        self.assertEqual((len(self._texts()), len(self.restarts)), (1, 1))

    # the group itself

    def test_a_house_notice_waits_for_whatsapp_and_comes_once(self) -> None:
        self.waha.fail_chats = {_GROUP}
        svc = self._washing()
        self.assertEqual(self.waha.sent, [])
        self.waha.fail_chats = set()
        self._minutes(svc, 5)
        self.assertEqual(len(self._texts()), 1)

    def test_switched_off_or_without_a_group_nothing_is_sent(self) -> None:
        svc = self._service("appliance_done")
        self.notice_store.set_house_notice("appliance_done", False)
        self.notice_store.appliances = [_WASHER]
        self._set(_PHASE, "Rinsing")
        svc.tick()
        self._set(_PHASE, "Finished")
        self._minutes(svc, 40)
        self.assertEqual(self._texts(), [])


if __name__ == "__main__":
    unittest.main()
