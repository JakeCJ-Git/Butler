"""Tests for Butler proactive notices (`butler/notices.py`)."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from butler.calendars import CalendarStore
from butler.files import FileTypeInfo, compute_sha256
from butler.ha_client import HAClient, HAConnectionError
from butler.identity import PeopleStore, PersonRegistry
from butler.lists import ListStore
from butler.location import LocationStore
from butler.message_store import MessageStore
from butler.notices import NOTICE_KINDS, NoticeScheduler, NoticeService, NoticeStore
from butler.reminders import TZ_PLUS8, ReminderStore
from butler.vault import VaultStore


class _FakeClock:
    def __init__(self, dt: datetime) -> None:
        self.now = dt if dt.tzinfo is not None else dt.replace(tzinfo=TZ_PLUS8)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: Any) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


class _FakeWaha:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail_chats: set[str] = set()
        self._seq = 0

    def send_text(self, chat_id: str, text: str) -> dict[str, Any]:
        if chat_id in self.fail_chats:
            raise RuntimeError(f"send failed for {chat_id}")
        self._seq += 1
        self.sent.append((chat_id, text))
        return {"id": f"wamid_{self._seq}"}


class _FakeHA:
    def __init__(self) -> None:
        self.down = False
        self.states: dict[str, dict[str, Any]] = {
            "weather.home": {
                "entity_id": "weather.home",
                "state": "partlycloudy",
                "attributes": {"temperature": 31, "supported_features": 3},
            }
        }
        self.hourly_forecast: list[dict[str, Any]] = []
        self.daily_forecast: list[dict[str, Any]] = []
        self.calendars: dict[str, list[dict[str, Any]]] = {}
        self.past: dict[str, list[dict[str, Any]]] = {}

    def get_history(self, entity_ids: list[str], start: datetime, end: datetime) -> dict[str, list[dict[str, Any]]]:
        if self.down:
            raise HAConnectionError("ha unreachable")
        out: dict[str, list[dict[str, Any]]] = {}
        for entity in entity_ids:
            rows = [r for r in self.past.get(entity, []) if datetime.fromisoformat(r["last_changed"]) <= end]
            old = [r for r in rows if datetime.fromisoformat(r["last_changed"]) <= start]
            if rows:
                out[entity] = [{**r, "last_changed": start.isoformat()} for r in old[-1:]] + rows[len(old):]
        return out

    def get_states(self) -> list[dict[str, Any]]:
        if self.down:
            raise HAConnectionError("ha unreachable")
        return list(self.states.values())

    def get_state(self, entity_id: str) -> dict[str, Any]:
        if self.down:
            raise HAConnectionError("ha unreachable")
        return dict(self.states[entity_id])

    def call_service(
        self,
        domain: str,
        service: str,
        data: dict[str, Any] | None = None,
        *,
        return_response: bool = False,
    ) -> Any:
        if self.down:
            raise HAConnectionError("ha unreachable")
        if domain == "weather" and service == "get_forecasts":
            eid = (data or {}).get("entity_id", "weather.home")
            kind = (data or {}).get("type", "hourly")
            fc = self.hourly_forecast if kind == "hourly" else self.daily_forecast
            return {"service_response": {eid: {"forecast": list(fc)}}}
        return {}

    def get_calendar_events(self, entity_id: str, start: str, end: str) -> list[dict[str, Any]]:
        if self.down:
            raise HAConnectionError("ha unreachable")
        return list(self.calendars.get(entity_id, []))


class TestNotices(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "butler.db"

        self.clock = _FakeClock(datetime(2026, 12, 23, 6, 55, tzinfo=TZ_PLUS8))
        self.waha = _FakeWaha()
        self.ha = _FakeHA()

        self.people_store = PeopleStore(self.db_path)
        self.people_store.add_person("p_owner", "阿伟", "owner", default_room="主卧")
        self.people_store.add_person("p_mei", "阿美", "family", default_room="次卧")
        self.people_store.add_person("p_hua", "阿华", "family", default_room="书房")
        self.people_store.add_person("p_guard", "老王", "security")
        self.people_store.bind("60110000001@c.us", "p_owner")
        self.people_store.bind("60110000002@c.us", "p_mei")
        self.people_store.bind("60110000003@c.us", "p_hua")
        self.people_store.bind("60110000009@c.us", "p_guard")

        self.registry = PersonRegistry(people_store=self.people_store, sqlite_path=self.db_path)
        self.msg_store = MessageStore(self.db_path)
        self.cal_store = CalendarStore(self.db_path)
        self.rem_store = ReminderStore(self.db_path, now_fn=self.clock)
        self.list_store = ListStore(self.db_path, now_fn=self.clock)
        self.vault_store = VaultStore(
            self.db_path,
            vault_dir=self.root / "vault",
            staging_dir=self.root / "vault_staged",
            now_fn=self.clock,
        )
        self.loc_store = LocationStore(self.db_path)
        self.notice_store = NoticeStore(self.db_path, now_fn=self.clock)

        for store in (
            self.notice_store,
            self.loc_store,
            self.vault_store,
            self.list_store,
            self.rem_store,
            self.cal_store,
            self.msg_store,
            self.registry,
            self.people_store,
        ):
            self.addCleanup(store.close)

    def _service(self, *, notice_store: NoticeStore | None = None) -> NoticeService:
        return NoticeService(
            store=notice_store or self.notice_store,
            people_store=self.people_store,
            person_registry=self.registry,
            waha_client=self.waha,
            message_store=self.msg_store,
            ha_client=self.ha,
            calendar_store=self.cal_store,
            reminder_store=self.rem_store,
            list_store=self.list_store,
            vault_store=self.vault_store,
            location_store=self.loc_store,
            now_fn=self.clock,
        )

    def _restart_service(self) -> NoticeService:
        self.notice_store.close()
        self.notice_store = NoticeStore(self.db_path, now_fn=self.clock)
        self.addCleanup(self.notice_store.close)
        return self._service(notice_store=self.notice_store)

    def test_defaults_off_owner_only_toggle_and_overview_missing_settings(self) -> None:
        svc = self._service()
        for kind in NOTICE_KINDS:
            for pid in ("p_owner", "p_mei", "p_hua", "p_guard"):
                self.assertFalse(self.notice_store.is_enabled(pid, kind))

        # Family member or guard cannot toggle notices
        res_fam = svc.set_person_notice(actor_person_id="p_mei", target_person_id="p_mei", kind="doorbell", enabled=True)
        self.assertFalse(res_fam["ok"])
        res_sec = svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_guard", kind="doorbell", enabled=True)
        self.assertFalse(res_sec["ok"])

        # Owner switches on the doorbell without saying which -> stays OFF and shows in overview
        res_ok = svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_owner", kind="doorbell", enabled=True)
        self.assertTrue(res_ok["ok"])
        ov = svc.owner_overview()
        bell = next(i for i in ov["items"] if i["kind"] == "doorbell")
        self.assertFalse(bell["active"])
        self.assertEqual(bell["missing_settings"], ["doorbell_entities"])
        self.assertIn("门铃实体", ov["summary"])

        self.assertEqual(svc.tick(), 0)
        self.assertEqual(self.waha.sent, [])

    def test_morning_briefing_privacy_weather_only_and_restart(self) -> None:
        svc = self._service()
        self.notice_store.weather_entity_id = "weather.home"
        self.ha.hourly_forecast = [
            {
                "datetime": "2026-12-23T08:00:00+08:00",
                "condition": "sunny",
                "temperature": 33,
                "precipitation_probability": 10,
            }
        ]
        self.cal_store.set_family_calendar("calendar.family")
        self.cal_store.set_person_calendar("p_owner", "calendar.owner")
        self.cal_store.set_person_calendar("p_mei", "calendar.mei")
        self.ha.calendars["calendar.family"] = [
            {"summary": "全家吃晚饭", "start": {"dateTime": "2026-12-23T19:00:00+08:00"}, "end": {"dateTime": "2026-12-23T20:00:00+08:00"}}
        ]
        self.ha.calendars["calendar.owner"] = [
            {"summary": "阿伟私人牙医", "start": {"dateTime": "2026-12-23T10:00:00+08:00"}, "end": {"dateTime": "2026-12-23T11:00:00+08:00"}}
        ]
        self.ha.calendars["calendar.mei"] = [
            {"summary": "阿美秘密约会", "start": {"dateTime": "2026-12-23T14:00:00+08:00"}, "end": {"dateTime": "2026-12-23T15:00:00+08:00"}}
        ]
        self.rem_store.create_reminder(
            owner_person_id="p_owner",
            owner_name="阿伟",
            chat_id="60110000001@c.us",
            text="交水电费",
            anchor_at=datetime(2026, 12, 23, 12, 0, tzinfo=TZ_PLUS8),
            next_fire_at=datetime(2026, 12, 23, 12, 0, tzinfo=TZ_PLUS8),
            repeat={"freq": "none", "interval": 1, "weekdays": []},
        )
        self.rem_store.create_reminder(
            owner_person_id="p_mei",
            owner_name="阿美",
            chat_id="60110000002@c.us",
            text="阿美买礼物",
            anchor_at=datetime(2026, 12, 23, 15, 0, tzinfo=TZ_PLUS8),
            next_fire_at=datetime(2026, 12, 23, 15, 0, tzinfo=TZ_PLUS8),
            repeat={"freq": "none", "interval": 1, "weekdays": []},
        )
        self.list_store.add_items(
            board="todo",
            texts=["买灯泡"],
            note="",
            added_by_id="p_owner",
            added_by_name="阿伟",
        )

        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_owner", kind="morning", enabled=True)
        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_mei", kind="morning", enabled=True)
        # p_hua stays OFF

        # 06:55 -> nothing
        self.assertEqual(svc.tick(), 0)

        # 07:00 -> sends once per enabled person
        self.clock.now = datetime(2026, 12, 23, 7, 0, tzinfo=TZ_PLUS8)
        self.assertEqual(svc.tick(), 2)
        sent_by_chat = dict(self.waha.sent)
        self.assertNotIn("60110000003@c.us", sent_by_chat)
        self.assertNotIn("60110000009@c.us", sent_by_chat)

        owner_msg = sent_by_chat["60110000001@c.us"]
        self.assertIn("阿伟私人牙医", owner_msg)
        self.assertIn("全家吃晚饭", owner_msg)
        self.assertIn("交水电费", owner_msg)
        self.assertIn("买灯泡", owner_msg)
        self.assertNotIn("阿美秘密约会", owner_msg)
        self.assertNotIn("阿美买礼物", owner_msg)

        mei_msg = sent_by_chat["60110000002@c.us"]
        self.assertIn("阿美秘密约会", mei_msg)
        self.assertIn("全家吃晚饭", mei_msg)
        self.assertIn("阿美买礼物", mei_msg)
        self.assertNotIn("阿伟私人牙医", mei_msg)
        self.assertNotIn("交水电费", mei_msg)

        # Restart at 07:05 -> NOT sent again
        self.clock.now = datetime(2026, 12, 23, 7, 5, tzinfo=TZ_PLUS8)
        svc2 = self._restart_service()
        self.assertEqual(svc2.tick(), 0)

        # Next day with nothing to say -> weather only
        self.ha.calendars["calendar.family"] = []
        self.ha.calendars["calendar.owner"] = []
        self.list_store.mark_done(board="todo", item_id="l1", done_by_id="p_owner", done_by_name="阿伟")
        self.clock.now = datetime(2026, 12, 24, 7, 0, tzinfo=TZ_PLUS8)
        self.ha.hourly_forecast = [
            {"datetime": "2026-12-24T08:00:00+08:00", "condition": "sunny", "temperature": 30}
        ]
        self.waha.sent.clear()
        svc2.set_person_notice(actor_person_id="p_owner", target_person_id="p_mei", kind="morning", enabled=False)
        self.assertEqual(svc2.tick(), 1)
        weather_only = self.waha.sent[0][1]
        self.assertIn("30°C", weather_only)
        self.assertNotIn("今日日程", weather_only)
        self.assertNotIn("待办事项", weather_only)

    def test_appliance_done_wait_flicker_door_open_and_restart(self) -> None:
        svc = self._service()
        self.notice_store.appliances = [
            {
                "id": "washer",
                "name": "洗衣机",
                "running_entity_id": "binary_sensor.washer_running",
                "door_entity_id": "binary_sensor.washer_door",
            }
        ]
        self.notice_store.door_shut_minutes = 10
        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_mei", kind="appliance_done", enabled=True)

        self.clock.now = datetime(2026, 12, 23, 10, 0, tzinfo=TZ_PLUS8)
        self.ha.states["binary_sensor.washer_running"] = {"entity_id": "binary_sensor.washer_running", "state": "on"}
        self.ha.states["binary_sensor.washer_door"] = {"entity_id": "binary_sensor.washer_door", "state": "off"}
        self.assertEqual(svc.tick(), 0)

        # Finishes at 10:10, door closed
        self.clock.advance(minutes=10)
        self.ha.states["binary_sensor.washer_running"] = {"entity_id": "binary_sensor.washer_running", "state": "off"}
        self.assertEqual(svc.tick(), 0)

        # Flicker back to on at 10:15 cancels the timer; unavailable also ignored
        self.clock.advance(minutes=5)
        self.ha.states["binary_sensor.washer_running"] = {"entity_id": "binary_sensor.washer_running", "state": "on"}
        self.assertEqual(svc.tick(), 0)
        self.ha.states["binary_sensor.washer_running"] = {"entity_id": "binary_sensor.washer_running", "state": "unavailable"}
        self.assertEqual(svc.tick(), 0)

        # Really finishes at 10:20
        self.clock.advance(minutes=5)
        self.ha.states["binary_sensor.washer_running"] = {"entity_id": "binary_sensor.washer_running", "state": "off"}
        self.assertEqual(svc.tick(), 0)

        # At 10:29 -> only 9 mins -> nothing
        self.clock.advance(minutes=9)
        self.assertEqual(svc.tick(), 0)

        # At 10:30 -> 10 mins -> fires once!
        self.clock.advance(minutes=1)
        self.assertEqual(svc.tick(), 1)
        self.assertIn("洗衣机", self.waha.sent[0][1])

        # Restart while door still shut -> not again
        svc = self._restart_service()
        self.clock.advance(minutes=5)
        self.assertEqual(svc.tick(), 0)

        # Next cycle, but door opens before 10 mins -> nothing!
        self.ha.states["binary_sensor.washer_running"] = {"entity_id": "binary_sensor.washer_running", "state": "on"}
        svc.tick()
        self.clock.advance(minutes=5)
        self.ha.states["binary_sensor.washer_running"] = {"entity_id": "binary_sensor.washer_running", "state": "off"}
        svc.tick()
        self.clock.advance(minutes=5)
        self.ha.states["binary_sensor.washer_door"] = {"entity_id": "binary_sensor.washer_door", "state": "on"}
        svc.tick()
        self.clock.advance(minutes=10)
        self.ha.states["binary_sensor.washer_door"] = {"entity_id": "binary_sensor.washer_door", "state": "off"}
        self.assertEqual(svc.tick(), 0)

    def test_doorbell_and_low_battery_flicker_and_restart(self) -> None:
        svc = self._service()
        self.notice_store.doorbell_entities = [{"entity_id": "binary_sensor.front_bell", "name": "前门门铃"}]
        self.notice_store.battery_entities = [{"entity_id": "sensor.lock_battery", "name": "大门门锁"}]
        self.notice_store.battery_low_pct = 20
        self.notice_store.battery_ok_pct = 80

        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_owner", kind="doorbell", enabled=True)
        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_owner", kind="low_battery", enabled=True)

        self.clock.now = datetime(2026, 12, 23, 13, 0, tzinfo=TZ_PLUS8)
        self.ha.states["binary_sensor.front_bell"] = {"entity_id": "binary_sensor.front_bell", "state": "off"}
        self.ha.states["sensor.lock_battery"] = {"entity_id": "sensor.lock_battery", "state": "80"}
        self.assertEqual(svc.tick(), 0)

        # Bell pressed + battery drops
        self.ha.states["binary_sensor.front_bell"] = {"entity_id": "binary_sensor.front_bell", "state": "on"}
        self.ha.states["sensor.lock_battery"] = {"entity_id": "sensor.lock_battery", "state": "15"}
        self.assertEqual(svc.tick(), 2)

        # Unavailable flicker & restart -> nothing again
        self.ha.states["binary_sensor.front_bell"] = {"entity_id": "binary_sensor.front_bell", "state": "unavailable"}
        self.ha.states["sensor.lock_battery"] = {"entity_id": "sensor.lock_battery", "state": "unavailable"}
        svc = self._restart_service()
        self.assertEqual(svc.tick(), 0)
        self.ha.states["binary_sensor.front_bell"] = {"entity_id": "binary_sensor.front_bell", "state": "on"}
        self.ha.states["sensor.lock_battery"] = {"entity_id": "sensor.lock_battery", "state": "14"}
        self.assertEqual(svc.tick(), 0)

        # Recover then trigger again -> fires once more
        self.ha.states["binary_sensor.front_bell"] = {"entity_id": "binary_sensor.front_bell", "state": "off"}
        self.ha.states["sensor.lock_battery"] = {"entity_id": "sensor.lock_battery", "state": "95"}
        svc.tick()
        self.ha.states["binary_sensor.front_bell"] = {"entity_id": "binary_sensor.front_bell", "state": "on"}
        self.assertEqual(svc.tick(), 1)

    def test_left_home_devices_on_only_counts_agreed_location_and_waits(self) -> None:
        svc = self._service()
        self.notice_store.watched_device_entities = [{"entity_id": "light.living", "name": "客厅灯"}]
        self.notice_store.away_minutes = 15
        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_owner", kind="left_home_devices_on", enabled=True)

        # Everybody in the household must have shared location; if p_hua did not agree, nothing triggers.
        self.loc_store.set("p_owner", "person.owner", True)
        self.loc_store.set("p_mei", "person.mei", True)
        self.loc_store.set("p_hua", "person.hua", False)

        self.ha.states["person.owner"] = {"entity_id": "person.owner", "state": "not_home"}
        self.ha.states["person.mei"] = {"entity_id": "person.mei", "state": "not_home"}
        self.ha.states["person.hua"] = {"entity_id": "person.hua", "state": "not_home"}
        self.ha.states["light.living"] = {"entity_id": "light.living", "state": "on"}

        self.clock.now = datetime(2026, 12, 23, 14, 0, tzinfo=TZ_PLUS8)
        self.assertEqual(svc.tick(), 0)
        self.clock.advance(minutes=20)
        self.assertEqual(svc.tick(), 0)
        self.assertIn("阿华", svc.owner_overview()["summary"])

        # Once all three members share location and all are away for 15 minutes -> fires once
        self.loc_store.set("p_hua", "person.hua", True)
        self.assertEqual(svc.tick(), 0)  # timer starts now
        self.clock.advance(minutes=14)
        self.assertEqual(svc.tick(), 0)
        self.clock.advance(minutes=1)
        self.assertEqual(svc.tick(), 1)
        self.assertIn("客厅灯", self.waha.sent[0][1])

        # Restart while still away -> not again
        svc = self._restart_service()
        self.clock.advance(minutes=10)
        self.assertEqual(svc.tick(), 0)

        # Someone returns home, then leaves again with light off -> nothing
        self.ha.states["person.mei"] = {"entity_id": "person.mei", "state": "home"}
        svc.tick()
        self.ha.states["person.mei"] = {"entity_id": "person.mei", "state": "not_home"}
        self.ha.states["light.living"] = {"entity_id": "light.living", "state": "off"}
        svc.tick()
        self.clock.advance(minutes=20)
        self.assertEqual(svc.tick(), 0)

    def test_ha_unreachable_down_and_back_once_across_restart(self) -> None:
        svc = self._service()
        self.notice_store.ha_down_minutes = 5
        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_owner", kind="ha_unreachable", enabled=True)

        self.clock.now = datetime(2026, 12, 23, 15, 0, tzinfo=TZ_PLUS8)
        self.assertEqual(svc.tick(), 0)  # HA is up

        self.ha.down = True
        self.assertEqual(svc.tick(), 0)  # down timer starts
        self.clock.advance(minutes=5)
        self.assertEqual(svc.tick(), 1)
        self.assertIn("连不上", self.waha.sent[0][1])

        # Restart while still down -> not again
        svc = self._restart_service()
        self.assertEqual(svc.tick(), 0)

        # HA comes back -> once
        self.ha.down = False
        self.assertEqual(svc.tick(), 1)
        self.assertIn("恢复了", self.waha.sent[1][1])

        # Restart after recovery -> not again
        svc = self._restart_service()
        self.assertEqual(svc.tick(), 0)

    def test_doc_expiry_with_privacy_and_same_minute_burst(self) -> None:
        svc = self._service()
        self.clock.now = datetime(2026, 12, 23, 9, 0, tzinfo=TZ_PLUS8)

        # Private doc for p_owner expiring in 30 days, shared doc expiring in 7 days, deleted doc ignored, 35d ignored
        pdf_bytes = b"%PDF-1.4\n"
        pdf_type = FileTypeInfo(kind="pdf", mime_type="application/pdf", ext=".pdf")
        s1 = self.vault_store.create_staged_upload(
            owner_person_id="p_owner",
            owner_name="阿伟",
            chat_id="60110000001@c.us",
            chat_type="dm",
            original_filename="passport.pdf",
            file_type=pdf_type,
            data=pdf_bytes,
            sha256=compute_sha256(pdf_bytes),
            extracted_text="Passport Valid until 2027-01-22",
            is_identity_doc=True,
            suggested_label="阿伟的护照",
            detected_expiry_iso="2027-01-22",
        )
        self.vault_store.save_from_staged(
            staging_id=s1["staging_id"],
            owner_person_id="p_owner",
            title="阿伟护照",
            safe_label="阿伟的护照",
            visibility="private",
            sensitive=True,
            tags=["护照"],
        )

        s2 = self.vault_store.create_staged_upload(
            owner_person_id="p_owner",
            owner_name="阿伟",
            chat_id="60110000001@c.us",
            chat_type="dm",
            original_filename="insurance.pdf",
            file_type=pdf_type,
            data=pdf_bytes,
            sha256=compute_sha256(pdf_bytes),
            extracted_text="Policy Valid until 2026-12-30",
            is_identity_doc=False,
            suggested_label="房屋保险",
            detected_expiry_iso="2026-12-30",
        )
        self.vault_store.save_from_staged(
            staging_id=s2["staging_id"],
            owner_person_id="p_owner",
            title="房屋保险",
            safe_label="房屋保险",
            visibility="shared",
            sensitive=False,
            tags=["保险"],
        )

        s3 = self.vault_store.create_staged_upload(
            owner_person_id="p_owner",
            owner_name="阿伟",
            chat_id="60110000001@c.us",
            chat_type="dm",
            original_filename="other.pdf",
            file_type=pdf_type,
            data=pdf_bytes,
            sha256=compute_sha256(pdf_bytes),
            extracted_text="Valid until 2027-01-27",  # 35 days -> should NOT notify
            is_identity_doc=False,
            suggested_label="其他",
            detected_expiry_iso="2027-01-27",
        )
        self.vault_store.save_from_staged(
            staging_id=s3["staging_id"],
            owner_person_id="p_owner",
            title="其他",
            safe_label="其他",
            visibility="shared",
            sensitive=False,
            tags=[],
        )

        s4 = self.vault_store.create_staged_upload(
            owner_person_id="p_owner",
            owner_name="阿伟",
            chat_id="60110000001@c.us",
            chat_type="dm",
            original_filename="deleted.pdf",
            file_type=pdf_type,
            data=pdf_bytes,
            sha256=compute_sha256(pdf_bytes),
            extracted_text="Valid until 2026-12-30",
            is_identity_doc=False,
            suggested_label="已删文件",
            detected_expiry_iso="2026-12-30",
        )
        d4 = self.vault_store.save_from_staged(
            staging_id=s4["staging_id"],
            owner_person_id="p_owner",
            title="已删文件",
            safe_label="已删文件",
            visibility="shared",
            sensitive=False,
            tags=[],
        )
        self.vault_store.set_deleted(d4["doc_id"], True)

        # Also fire doorbell in the same minute while p_hua fails to send (must not stop p_owner/p_mei!)
        self.notice_store.doorbell_entities = [{"entity_id": "binary_sensor.bell", "name": "大门门铃"}]
        self.ha.states["binary_sensor.bell"] = {"entity_id": "binary_sensor.bell", "state": "on"}
        self.waha.fail_chats.add("60110000003@c.us")

        for pid in ("p_owner", "p_mei", "p_hua"):
            svc.set_person_notice(actor_person_id="p_owner", target_person_id=pid, kind="doc_expiry", enabled=True)
            svc.set_person_notice(actor_person_id="p_owner", target_person_id=pid, kind="doorbell", enabled=True)

        # Expected in this single minute:
        # - p_owner: 护照(30d), 保险(7d) combined as 1 daily msg + doorbell = 2
        # - p_mei: 保险(7d) as 1 daily msg + doorbell = 2 (NO 护照!)
        # - p_hua: fails in waha -> 0 sent, must not lose p_owner/p_mei's 4 messages
        sched = NoticeScheduler(service=svc, now_fn=self.clock)
        self.assertEqual(sched.tick(), 4)

        owner_texts = [txt for chat, txt in self.waha.sent if chat == "60110000001@c.us"]
        mei_texts = [txt for chat, txt in self.waha.sent if chat == "60110000002@c.us"]
        self.assertEqual(len(owner_texts), 2)
        self.assertEqual(len(mei_texts), 2)
        self.assertFalse(any("护照" in t for t in mei_texts))
        self.assertTrue(any("30 天" in t for t in owner_texts))
        self.assertTrue(any("7 天" in t for t in mei_texts))

        # Outbox recorded all attempts
        outbox = self.msg_store.list_outbox()
        self.assertEqual(sum(1 for r in outbox if r["status"] == "sent"), 4)
        self.assertGreaterEqual(sum(1 for r in outbox if r["status"] == "failed"), 1)

        # Restart same day -> not again
        svc = self._restart_service()
        self.assertEqual(svc.tick(), 0)

    def test_appliance_power_sensor_and_scheduler_start_stop(self) -> None:
        svc = self._service()
        self.notice_store.appliances = [
            {
                "id": "dryer",
                "name": "烘干机",
                "running_entity_id": "sensor.dryer_power",
                "door_entity_id": "binary_sensor.dryer_door",
                "power_above": 15.0,
            }
        ]
        self.notice_store.door_shut_minutes = 5
        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_owner", kind="appliance_done", enabled=True)

        self.clock.now = datetime(2026, 12, 23, 16, 0, tzinfo=TZ_PLUS8)
        self.ha.states["sensor.dryer_power"] = {"entity_id": "sensor.dryer_power", "state": "1200"}
        self.ha.states["binary_sensor.dryer_door"] = {"entity_id": "binary_sensor.dryer_door", "state": "off"}
        self.assertEqual(svc.tick(), 0)

        # Finished while Butler restarts; elapsed >= 5 mins via HA last_changed
        self.clock.advance(minutes=10)
        self.ha.states["sensor.dryer_power"] = {
            "entity_id": "sensor.dryer_power",
            "state": "2.5",
            "last_changed": "2026-12-23T16:04:00+08:00",
        }
        svc = self._restart_service()
        sched = NoticeScheduler(service=svc, now_fn=self.clock)
        sched.start()
        try:
            # Give initial tick a moment, then stop cleanly
            import time
            deadline = time.monotonic() + 2.0
            while not self.waha.sent and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            sched.stop()
        self.assertEqual(len(self.waha.sent), 1)
        self.assertIn("烘干机", self.waha.sent[0][1])

    def test_doorbell_websocket_subscription_and_reconnect(self) -> None:
        import base64
        import hashlib
        import json
        import socket
        import struct
        import threading
        import time

        guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]
        self.addCleanup(srv.close)

        def send_ws_text(conn: socket.socket, obj: dict[str, Any]) -> None:
            payload = json.dumps(obj).encode("utf-8")
            hdr = bytearray([0x81])
            if len(payload) < 126:
                hdr.append(len(payload))
            else:
                hdr.append(126)
                hdr.extend(struct.pack("!H", len(payload)))
            conn.sendall(bytes(hdr) + payload)

        def recv_ws_text(conn: socket.socket) -> dict[str, Any]:
            b0, b1 = conn.recv(2)
            length = b1 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", conn.recv(2))
            mask = conn.recv(4) if (b1 & 0x80) else b""
            data = bytearray()
            while len(data) < length:
                data.extend(conn.recv(length - len(data)))
            if mask:
                data = bytearray(b ^ mask[i & 3] for i, b in enumerate(data))
            return json.loads(data.decode("utf-8"))

        connections = 0
        stop_srv = threading.Event()

        def run_ws_server() -> None:
            nonlocal connections
            srv.settimeout(0.5)
            while not stop_srv.is_set() and connections < 2:
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                try:
                    raw = b""
                    while b"\r\n\r\n" not in raw:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        raw += chunk
                    header_text = raw.decode("iso-8859-1", errors="replace")
                    first_line = header_text.split("\r\n", 1)[0]
                    if " /api/states" in first_line:
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n[]"
                        )
                        continue
                    connections += 1
                    key = ""
                    for line in header_text.split("\r\n"):
                        if line.lower().startswith("sec-websocket-key:"):
                            key = line.split(":", 1)[1].strip()
                    accept = base64.b64encode(hashlib.sha1((key + guid).encode("ascii")).digest()).decode("ascii")
                    conn.sendall(
                        (
                            "HTTP/1.1 101 Switching Protocols\r\n"
                            "Upgrade: websocket\r\n"
                            "Connection: Upgrade\r\n"
                            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                        ).encode("ascii")
                    )
                    send_ws_text(conn, {"type": "auth_required"})
                    auth = recv_ws_text(conn)
                    if auth.get("type") != "auth":
                        continue
                    send_ws_text(conn, {"type": "auth_ok"})
                    sub = recv_ws_text(conn)
                    send_ws_text(conn, {"id": sub["id"], "type": "result", "success": True, "result": None})
                    ts = f"2026-12-23T14:00:0{connections}+08:00"
                    send_ws_text(
                        conn,
                        {
                            "id": sub["id"],
                            "type": "event",
                            "event": {
                                "event_type": "state_changed",
                                "data": {
                                    "entity_id": "binary_sensor.ws_bell",
                                    "new_state": {
                                        "entity_id": "binary_sensor.ws_bell",
                                        "state": "on",
                                        "last_changed": ts,
                                    },
                                },
                            },
                        },
                    )
                    # Simulate off then drop connection to force reconnect on first connection
                    if connections == 1:
                        send_ws_text(
                            conn,
                            {
                                "id": sub["id"],
                                "type": "event",
                                "event": {
                                    "event_type": "state_changed",
                                    "data": {
                                        "entity_id": "binary_sensor.ws_bell",
                                        "new_state": {
                                            "entity_id": "binary_sensor.ws_bell",
                                            "state": "off",
                                            "last_changed": "2026-12-23T14:00:01+08:00",
                                        },
                                    },
                                },
                            },
                        )
                        time.sleep(0.05)
                    else:
                        while not stop_srv.is_set():
                            time.sleep(0.05)
                finally:
                    conn.close()

        t = threading.Thread(target=run_ws_server, daemon=True)
        t.start()
        self.addCleanup(stop_srv.set)

        ha_ws = HAClient(base_url=f"http://127.0.0.1:{port}", token="tok_test")
        svc = NoticeService(
            store=self.notice_store,
            people_store=self.people_store,
            person_registry=self.registry,
            waha_client=self.waha,
            message_store=self.msg_store,
            ha_client=ha_ws,
            now_fn=self.clock,
        )
        self.notice_store.doorbell_entities = [{"entity_id": "binary_sensor.ws_bell", "name": "前门门铃"}]
        svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_owner", kind="doorbell", enabled=True)
        self.clock.now = datetime(2026, 12, 23, 14, 0, 10, tzinfo=TZ_PLUS8)

        sched = NoticeScheduler(service=svc, now_fn=self.clock, ws_reconnect_delay=0.05)
        sched.start()
        try:
            deadline = time.monotonic() + 3.0
            while len(self.waha.sent) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            stop_srv.set()
            sched.stop()
        self.assertEqual(len(self.waha.sent), 2)
        self.assertEqual(connections, 2)

    def test_doorbell_websocket_auth_error_logged_once_as_error(self) -> None:
        import base64
        import hashlib
        import json
        import logging
        import socket
        import struct
        import threading
        import time

        guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        port = srv.getsockname()[1]
        self.addCleanup(srv.close)

        def send_ws_text(conn: socket.socket, obj: dict[str, Any]) -> None:
            payload = json.dumps(obj).encode("utf-8")
            conn.sendall(bytes([0x81, len(payload)]) + payload)

        def recv_ws_text(conn: socket.socket) -> dict[str, Any]:
            _, b1 = conn.recv(2)
            length = b1 & 0x7F
            mask = conn.recv(4) if (b1 & 0x80) else b""
            data = bytearray(conn.recv(length))
            if mask:
                data = bytearray(b ^ mask[i & 3] for i, b in enumerate(data))
            return json.loads(data.decode("utf-8"))

        done = threading.Event()

        def run_auth_fail_server() -> None:
            srv.settimeout(1.0)
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                return
            with conn:
                raw = b""
                while b"\r\n\r\n" not in raw:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
                key = ""
                for line in raw.decode("iso-8859-1", errors="replace").split("\r\n"):
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                accept = base64.b64encode(hashlib.sha1((key + guid).encode("ascii")).digest()).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                send_ws_text(conn, {"type": "auth_required"})
                _ = recv_ws_text(conn)
                send_ws_text(conn, {"type": "auth_invalid", "message": "Invalid access token"})
                done.set()

        t = threading.Thread(target=run_auth_fail_server, daemon=True)
        t.start()

        ha_ws = HAClient(base_url=f"http://127.0.0.1:{port}", token="bad_tok")
        svc = NoticeService(store=self.notice_store, ha_client=ha_ws, now_fn=self.clock)
        self.notice_store.doorbell_entities = [{"entity_id": "binary_sensor.ws_bell", "name": "前门门铃"}]
        sched = NoticeScheduler(service=svc, now_fn=self.clock, ws_reconnect_delay=0.05)

        with self.assertLogs("butler.notices", level=logging.ERROR) as cm:
            sched.start()
            try:
                done.wait(timeout=2.0)
                time.sleep(0.15)
            finally:
                sched.stop()
        err_records = [r for r in cm.records if r.levelno == logging.ERROR]
        self.assertEqual(len(err_records), 1)


if __name__ == "__main__":
    unittest.main()
