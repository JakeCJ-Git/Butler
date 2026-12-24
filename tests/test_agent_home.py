"""Unit tests for butler/agent_home.py (Fix 2: copied rooms without enum, containment, step hints)."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatResponse, ChatUsage

from butler.agent_core import AgentScopeController, LocalModel, SessionStore
from butler.agent_home import _which, as_ordered, copy_out, home_tool, join, run_home, spaced, whole_or_own
from butler.agent_tools import ButlerTools
from butler.backend import LiveBackend
from butler.controller import ButlerConfig
from butler.ha_client import HAClient
from butler.home_devices import HomeDeviceRecord, HomeDeviceService, register_home_device_tools
from butler.identity import PersonRegistry
from butler.reminders import TZ_PLUS8

from .test_feature6_home_devices import _TEST_TOKEN, _FakeHAServer, _seed_household

NOW = datetime(2026, 12, 22, 13, 0, tzinfo=TZ_PLUS8)


class _HomeFixture:
    def __init__(self, folder: str) -> None:
        self.db_path = Path(folder) / "butler.db"
        self.ha = _FakeHAServer()
        self.people, self.reg, self.store = _seed_household(self.db_path)
        self._add_extra_devices()
        self.client = HAClient(self.ha.base_url, _TEST_TOKEN, timeout=2.0)
        self.backend = LiveBackend(caller="阿明", chat_id="1@c.us", person_registry=self.reg)
        self.service = HomeDeviceService(
            ha_client=self.client,
            device_store=self.store,
            backend=self.backend,
            confirm_timeout_seconds=0.4,
            poll_interval_seconds=0.04,
        )
        register_home_device_tools(self.backend, self.service)
        self.tools = ButlerTools(self.backend, lambda: NOW)
        self.entries: dict[str, dict[str, Any]] = {}

    def _add_extra_devices(self) -> None:
        with self.ha.lock:
            self.ha.states["light.hall_strip"] = {
                "entity_id": "light.hall_strip",
                "state": "off",
                "attributes": {"friendly_name": "大厅灯带", "supported_color_modes": ["brightness"], "brightness": None},
            }
            self.ha.states["light.up_guest"] = {
                "entity_id": "light.up_guest",
                "state": "on",
                "attributes": {"friendly_name": "楼上客卧灯", "supported_color_modes": ["onoff"]},
            }
            self.ha.states["light.up_hall"] = {
                "entity_id": "light.up_hall",
                "state": "on",
                "attributes": {"friendly_name": "楼上走道灯", "supported_color_modes": ["onoff"]},
            }
            self.ha.states["climate.north_ac"] = {
                "entity_id": "climate.north_ac",
                "state": "cool",
                "attributes": {
                    "friendly_name": "北卧空调",
                    "hvac_modes": ["off", "cool", "dry"],
                    "fan_modes": ["auto", "low", "medium", "high"],
                    "min_temp": 16,
                    "max_temp": 30,
                    "temperature": 24,
                    "current_temperature": 25,
                    "fan_mode": "low",
                },
            }
            self.ha.states["camera.porch_cam"] = {
                "entity_id": "camera.porch_cam",
                "state": "recording",
                "attributes": {"friendly_name": "门口摄像头"},
            }
            self.ha.areas.update(
                {
                    "light.hall_strip": "大厅",
                    "light.up_guest": "楼上客卧",
                    "light.up_hall": "楼上走道",
                    "climate.north_ac": "北卧",
                    "camera.porch_cam": "玄关",
                }
            )
        for rec in (
            HomeDeviceRecord("light.hall_strip", "light", "大厅灯带", ("客厅氛围灯",), "大厅", "shared"),
            HomeDeviceRecord("light.up_guest", "light", "楼上客卧灯", (), "楼上客卧", "shared"),
            HomeDeviceRecord("light.up_hall", "light", "楼上走道灯", (), "楼上走道", "shared"),
            HomeDeviceRecord("climate.north_ac", "climate", "北卧空调", (), "北卧", "personal", "p_fam"),
        ):
            self.store.upsert_device(rec)

    def run(self, **args: Any) -> dict[str, Any]:
        return self.tools.run("home", args, self.entries)

    def close(self) -> None:
        self.store.close()
        self.reg.close()
        self.people.close()
        self.ha.close()


class TestAgentHome(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.fx = _HomeFixture(self.tmp.name)
        self.addCleanup(self.fx.close)

    def test_rooms_has_no_enum_and_kind_is_optional_for_name(self) -> None:
        plain = ButlerTools(LiveBackend(caller="阿明"), lambda: NOW)
        self.assertNotIn("home", [t["name"] for t in plain.available()])

        home = next(t for t in self.fx.tools.available() if t["name"] == "home")
        props = home["input_schema"]["properties"]
        self.assertNotIn("enum", props["room"])
        self.assertEqual(home["input_schema"]["required"], ["room", "device", "action"])
        self.assertNotIn("when", props)
        self.assertNotIn("大厅灯带", str(home))  # the model never carries the device list

        # Pure name with kind omitted works cleanly.
        r = self.fx.run(action="on", device="空气净化器")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.fx.ha.snapshot_states()["switch.hall_purifier"]["state"], "on")

        # Exact name with mismatched kind still resolves inside the allowed room pool.
        self.fx.ha.apply_service_locked("switch", "turn_off", {"entity_id": "switch.hall_purifier"})
        r = self.fx.run(action="on", device="空气净化器")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.fx.ha.snapshot_states()["switch.hall_purifier"]["state"], "on")

    def test_rooms_containment_and_nonexistent_room_changes_nothing(self) -> None:
        # "楼上" matches BOTH 楼上客卧 and 楼上走道 without touching other rooms.
        before = self.fx.ha.snapshot_states()
        r = self.fx.run(action="off", room="楼上", device="灯")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.fx.ha.changed_entities(before), {"light.up_guest", "light.up_hall"})

        # Nonexistent room changes NOTHING and lists caller's available rooms.
        self.fx.ha.clear_calls()
        before = self.fx.ha.snapshot_states()
        r = self.fx.run(action="on", room="地下室", device="灯")
        self.assertFalse(r["ok"])
        self.assertIn("地下室", r["error"])
        self.assertIn("大厅", r["error"])
        self.assertIn("楼上客卧", r["error"])
        self.assertEqual(self.fx.ha.service_calls, [])
        self.assertEqual(self.fx.ha.changed_entities(before), set())

    def test_whole_home_via_rooms_and_multi_room(self) -> None:
        r = self.fx.run(action="on", room="大厅", device="灯")
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(r["done"]), 2)
        st = self.fx.ha.snapshot_states()
        self.assertEqual(st["light.hall_ceiling"]["state"], "on")
        self.assertEqual(st["light.hall_strip"]["state"], "on")

        # Whole-home words "全家" and "全部" both work beyond 8-device truncation.
        for word in ("全家", "全部"):
            self.fx.ha.apply_service_locked("light", "turn_on", {"entity_id": "light.hall_ceiling"})
            r = self.fx.run(action="off", room=word, device="灯")
            self.assertFalse(r["ok"])  # 阳台灯 offline
            self.assertTrue(any("阳台灯" in m and "离线" in m for m in r["not_done"]), r)
            self.assertEqual(self.fx.ha.snapshot_states()["light.hall_ceiling"]["state"], "off")

    def test_a_room_is_found_by_the_person_who_lives_there(self) -> None:
        for who, word, target in (("阿明", "妹妹", "小芳"), ("小芳", "哥哥", "阿明")):
            self.assertTrue(self.fx.reg.set_alias(who, word, target)["ok"])
        self.fx.people.update_person("p_fam", default_room="北卧")
        before = self.fx.ha.snapshot_states()
        self.assertTrue(self.fx.run(action="off", room="妹妹的房间", device="冷气")["ok"])
        self.assertEqual(self.fx.ha.changed_entities(before), {"climate.north_ac"})
        before = self.fx.ha.snapshot_states()
        self.assertFalse(self.fx.run(action="off", room="我叔叔房间", device="灯")["ok"])
        self.fx.people.update_person("p_owner", address="先生")
        self.assertTrue(self.fx.run(action="off", room="先生的房间", device="灯")["ok"])
        self.assertTrue(self.fx.run(action="on", room="我房间", device="灯")["ok"])
        self.assertTrue(self.fx.run(action="off", room="我的房间", device="灯")["ok"])
        self.assertEqual(self.fx.ha.changed_entities(before), {"light.study_desk"})

    def test_a_fan_behind_a_switch_and_two_lamps_with_one_name(self) -> None:
        rec = self.fx.store.get_device("switch.hall_purifier")
        self.fx.store.upsert_device(replace(rec, shown_as="fan", room_aliases=("楼下大厅",)))
        for eid in ("light.up_guest", "light.up_hall"):
            self.fx.store.upsert_device(replace(self.fx.store.get_device(eid), name="顶灯", room="楼上"))
        self.assertTrue(self.fx.run(action="on", room="楼下大厅", device="空气净化器")["ok"])
        self.assertEqual(self.fx.ha.snapshot_states()["switch.hall_purifier"]["state"], "on")
        self.assertEqual(len(self.fx.run(action="off", room="没说", device="顶灯")["done"]), 2)

    def test_name_exact_alias_containment_and_room_plus_kind(self) -> None:
        # Exact alias picks 1 device.
        r = self.fx.run(action="on", device="客厅主灯")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.fx.ha.snapshot_states()["light.hall_ceiling"]["state"], "on")
        self.assertEqual(self.fx.ha.snapshot_states()["light.hall_strip"]["state"], "off")

        # name="大厅灯" (room + kind) activates BOTH lights in 大厅 without asking.
        r = self.fx.run(action="on", device="大厅灯")
        self.assertTrue(r["ok"], r)
        st = self.fx.ha.snapshot_states()
        self.assertEqual(st["light.hall_ceiling"]["state"], "on")
        self.assertEqual(st["light.hall_strip"]["state"], "on")

        # Ambiguous containment with no kind asks with candidates.
        r = self.fx.run(action="on", device="大厅")
        self.assertFalse(r["ok"])
        self.assertIn("missing", r)
        self.assertGreaterEqual(len(r["candidates"]), 2)

    def test_default_room_and_caller_without_default_room(self) -> None:
        r = self.fx.run(action="off", device="灯")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.fx.ha.snapshot_states()["light.study_desk"]["state"], "off")

        r = self.fx.run(action="on", device="窗帘")
        self.assertFalse(r["ok"])
        self.assertIn("大厅窗帘", r["missing"])

        self.fx.people.add_person("p_guest", "阿华", "family", default_room="")
        new_reg = PersonRegistry(people_store=self.fx.people, sqlite_path=self.fx.db_path)
        self.addCleanup(new_reg.close)
        self.fx.backend.person_registry = new_reg
        self.fx.backend.caller = "阿华"
        r = self.fx.run(action="on", device="灯")
        self.assertFalse(r["ok"])
        self.assertIn("missing", r)
        self.assertIn("大厅", r["missing"])

    def test_ac_on_with_temperature_and_step_options(self) -> None:
        # Turn off AC first, then verify step mismatch changes NOTHING and gives options.
        self.assertTrue(self.fx.run(action="off", room="大厅", device="冷气")["ok"])
        self.fx.ha.clear_calls()
        r = self.fx.run(action="on", room="大厅", device="冷气", setting="temperature", number=24.5)
        self.assertFalse(r["ok"])
        self.assertIn("24度", r["error"])
        self.assertIn("25度", r["error"])
        self.assertEqual(self.fx.ha.snapshot_states()["climate.hall_ac"]["state"], "off")
        self.assertEqual(self.fx.ha.service_calls, [])

        # Valid temperature turns AC ON and sets temperature together.
        r = self.fx.run(action="on", room="大厅", device="冷气", setting="temperature", number=24)
        self.assertTrue(r["ok"], r)
        ac = self.fx.ha.snapshot_states()["climate.hall_ac"]
        self.assertEqual(ac["state"], "cool")
        self.assertEqual(ac["attributes"]["temperature"], 24.0)

        # AC without integer step turns ON and sets 24.5°C.
        self.assertTrue(self.fx.run(action="off", room="北卧", device="冷气")["ok"])
        r = self.fx.run(action="on", room="北卧", device="冷气", setting="temperature", number=24.5)
        self.assertTrue(r["ok"], r)
        nac = self.fx.ha.snapshot_states()["climate.north_ac"]
        self.assertEqual(nac["state"], "cool")
        self.assertEqual(nac["attributes"]["temperature"], 24.5)

        # Setting temperature alone on an off AC notes it is still off.
        self.assertTrue(self.fx.run(action="off", room="大厅", device="冷气")["ok"])
        r = self.fx.run(action="set", room="大厅", device="冷气", setting="temperature", number=23)
        self.assertTrue(r["ok"], r)
        self.assertIn("已打开", str(r))

    def test_set_parameters_and_capability_rejection(self) -> None:
        self.assertTrue(self.fx.run(action="set", room="书房", device="灯", setting="brightness", number=50)["ok"])
        self.assertEqual(self.fx.ha.snapshot_states()["light.study_desk"]["attributes"]["brightness"], 128)
        self.assertTrue(self.fx.run(action="set", room="书房", device="灯", setting="color_temp", number=3000)["ok"])
        self.assertEqual(self.fx.ha.snapshot_states()["light.study_desk"]["attributes"]["color_temp_kelvin"], 3000)
        self.assertTrue(self.fx.run(action="set", room="大厅", device="冷气", setting="mode", mode="除湿")["ok"])
        self.assertEqual(self.fx.ha.snapshot_states()["climate.hall_ac"]["state"], "dry")
        self.assertFalse(self.fx.run(action="set", room="大厅", device="冷气", setting="mode", mode="制热")["ok"])
        self.assertTrue(self.fx.run(action="set", room="大厅", device="冷气", wind="高风")["ok"])
        self.assertEqual(self.fx.ha.snapshot_states()["climate.hall_ac"]["attributes"]["fan_mode"], "high")
        self.assertTrue(self.fx.run(action="set", room="大厅", device="冷气", swing="开")["ok"])
        self.assertEqual(self.fx.ha.snapshot_states()["climate.hall_ac"]["attributes"]["swing_mode"], "Auto")
        self.assertTrue(self.fx.run(action="off", room="大厅", device="冷气", swing="摆动")["ok"])
        self.assertEqual(self.fx.ha.snapshot_states()["climate.hall_ac"]["attributes"]["swing_mode"], "Off")
        self.assertTrue(self.fx.run(action="set", room="大厅", device="窗帘", setting="position", number=50)["ok"])
        self.assertEqual(self.fx.ha.snapshot_states()["cover.hall_curtain"]["attributes"]["current_position"], 50)
        self.assertIn("不支持调亮度", str(self.fx.run(action="set", room="厨房", device="灯", setting="brightness", number=40)))
        self.assertIn("只支持开关", str(self.fx.run(action="set", room="大厅", device="风扇", wind="高风")))

    def test_relative_changes_use_step_or_ask(self) -> None:
        self.assertTrue(self.fx.run(action="up", room="大厅", device="冷气", setting="temperature")["ok"])
        self.assertEqual(self.fx.ha.snapshot_states()["climate.hall_ac"]["attributes"]["temperature"], 26.0)
        self.assertTrue(self.fx.run(action="down", room="大厅", device="冷气", setting="temperature", number=2)["ok"])
        self.assertEqual(self.fx.ha.snapshot_states()["climate.hall_ac"]["attributes"]["temperature"], 24.0)

        self.fx.backend.caller = "小芳"
        r = self.fx.run(action="down", room="北卧", device="冷气", setting="temperature")
        self.assertFalse(r["ok"])
        self.assertIn("几度", r["missing"])

        self.fx.backend.caller = "阿明"
        self.assertIn("百分比", self.fx.run(action="up", room="书房", device="灯", setting="brightness")["missing"])
        self.assertTrue(self.fx.run(action="down", room="书房", device="灯", setting="brightness", number=20)["ok"])
        self.assertEqual(self.fx.ha.snapshot_states()["light.study_desk"]["attributes"]["brightness"], 153)
        self.assertFalse(self.fx.run(action="up", room="大厅", device="窗帘", setting="position")["ok"])
        self.assertTrue(self.fx.run(action="up", room="大厅", device="窗帘", setting="position", number=30)["ok"])
        self.assertEqual(self.fx.ha.snapshot_states()["cover.hall_curtain"]["attributes"]["current_position"], 30)
        self.assertTrue(self.fx.run(action="up", room="大厅", device="冷气", setting="fan_speed")["ok"])
        self.assertIn("最高档", str(self.fx.run(action="up", room="大厅", device="冷气", setting="fan_speed")))

    def test_permissions_offline_unconfirmed_already_and_forbidden(self) -> None:
        self.fx.backend.caller = "小芳"
        self.fx.ha.apply_service_locked("light", "turn_on", {"entity_id": "light.north_lamp"})
        self.fx.ha.clear_calls()
        before = self.fx.ha.snapshot_states()

        r = self.fx.run(action="off", room="书房", device="灯")
        self.assertFalse(r["ok"])
        self.assertIn("权限", r["error"])
        self.assertNotIn("可用的房间", r["error"])
        self.assertEqual(self.fx.ha.snapshot_states()["light.north_lamp"]["state"], "on")
        r = self.fx.run(action="off", device="书房灯")
        self.assertFalse(r["ok"])
        self.assertIn("权限", r["error"])

        self.fx.backend.caller = "老陈"
        self.assertIn("权限", self.fx.run(action="on", room="大厅", device="灯")["error"])
        self.fx.backend.caller = "阿明"
        self.assertFalse(self.fx.run(action="on", device="大门锁")["ok"])
        self.assertFalse(self.fx.run(action="off", device="门口摄像头")["ok"])
        self.assertIn("离线", self.fx.run(action="on", room="阳台", device="灯")["error"])
        r = self.fx.run(action="on", room="厨房", device="灯")
        self.assertTrue(r["ok"] and r.get("changed") is False)
        self.assertEqual(self.fx.ha.service_calls, [])
        self.assertEqual(self.fx.ha.changed_entities(before), set())

        self.fx.ha.fail_entities["fan.hall_fan"] = 500
        self.assertFalse(self.fx.run(action="on", room="大厅", device="风扇")["ok"])
        self.fx.ha.silent_entities.add("switch.patio_pump")
        r = self.fx.run(action="on", room="院子", device="开关")
        self.assertFalse(r["ok"])
        self.assertTrue(any("没有反应" in m or "不确定" in m for m in r["not_done"]), r)

    def test_lamps_named_after_a_spot_leave_the_rest_of_the_room_alone(self) -> None:
        for side in ("left", "right"):
            eid, name = f"light.desk_{side}", f"{'左' if side == 'left' else '右'}边电脑桌上面灯"
            with self.fx.ha.lock:
                self.fx.ha.states[eid] = {"entity_id": eid, "state": "on", "attributes": {"supported_color_modes": ["onoff"]}}
            self.fx.store.upsert_device(HomeDeviceRecord(eid, "light", name, (name.replace("电脑桌", "书桌"),), "楼上走道", "shared"))
        r = self.fx.run(room="没说", device="书桌上面的灯", action="off")
        self.assertTrue(r["ok"], r)
        self.assertEqual({e: self.fx.ha.states[e]["state"] for e in ("light.desk_left", "light.desk_right", "light.up_hall")},
                         {"light.desk_left": "off", "light.desk_right": "off", "light.up_hall": "on"})
        self.assertIn("楼上走道", r["where"])

    def test_all_of_a_kind_and_several_kinds_in_one_call(self) -> None:
        r = self.fx.run(room="楼上", device="所有的灯", action="off")
        self.assertEqual({self.fx.ha.states[e]["state"] for e in ("light.up_guest", "light.up_hall")}, {"off"}, r)
        r = self.fx.run(room="楼上", device="客卧灯、走道灯", action="on")
        self.assertEqual({self.fx.ha.states[e]["state"] for e in ("light.up_guest", "light.up_hall")}, {"on"}, r)
        r = self.fx.run(room="楼上", device="客卧灯，走道灯", action="off")
        self.assertEqual({self.fx.ha.states[e]["state"] for e in ("light.up_guest", "light.up_hall")}, {"off"}, r)

    def test_what_should_be_left_alone_is_left_alone(self) -> None:
        r = self.fx.run(room="楼上", device="灯", action="off", keep="走道灯")
        self.assertTrue(r["ok"], r)
        self.assertEqual([self.fx.ha.states[e]["state"] for e in ("light.up_guest", "light.up_hall")], ["off", "on"])

    def test_several_things_are_left_alone(self) -> None:
        before = self.fx.ha.snapshot_states()
        self.fx.run(room="楼上", device="灯", action="off", keep="走道灯，客卧灯")
        self.assertEqual(self.fx.ha.changed_entities(before), set())

    def test_nothing_happens_when_it_is_unclear_what_to_leave_alone(self) -> None:
        before = self.fx.ha.snapshot_states()
        r = self.fx.run(room="楼上", device="灯", action="off", keep="水晶灯笼")
        self.assertIn("水晶灯笼", r["missing"])
        self.assertEqual(self.fx.ha.changed_entities(before), set())

    def _add_lamps(self, name: str, *rooms: str) -> list[str]:
        ids = [f"light.extra_{i}" for i in range(len(rooms))]
        for eid, room in zip(ids, rooms):
            with self.fx.ha.lock:
                self.fx.ha.states[eid] = {"entity_id": eid, "state": "on", "attributes": {"friendly_name": name, "supported_color_modes": ["onoff"]}}
            self.fx.store.upsert_device(HomeDeviceRecord(eid, "light", name, (), room, "shared"))
        return ids

    def test_without_a_room_the_own_lamp_is_meant_even_if_another_is_called_just_that(self) -> None:
        other = self._add_lamps("台灯", "厨房")[0]
        with self.fx.ha.lock:
            self.fx.ha.states["light.study_desk"]["state"] = "on"
        r = self.fx.run(room="没说", device="台灯", action="off")
        self.assertTrue(r["ok"], r)
        self.assertEqual([self.fx.ha.states[e]["state"] for e in ("light.study_desk", other)], ["off", "on"])

    def test_a_name_that_many_rooms_have_is_asked_about(self) -> None:
        self._add_lamps("射灯", "厨房", "大厅")
        before = self.fx.ha.snapshot_states()
        r = self.fx.run(room="没说", device="射灯", action="off")
        self.assertIn("哪一间", r["missing"])
        self.assertEqual(self.fx.ha.changed_entities(before), set())

    def test_with_one_thing_concerned_an_unknown_one_to_keep_is_no_question(self) -> None:
        r = self.fx.run(room="大厅", device="风扇", action="off", keep="散热")
        self.assertTrue(r["ok"], r)

    def test_an_unknown_name_changes_nothing_and_lists_what_there_is(self) -> None:
        before = self.fx.ha.snapshot_states()
        r = self.fx.run(room="没说", device="鱼缸上面的灯", action="off")
        self.assertFalse(r["ok"])
        self.assertIn("楼上走道灯", r["error"])
        self.assertEqual(self.fx.ha.changed_entities(before), set())

    def test_an_ac_that_dries_itself_is_not_reported_as_stopped(self) -> None:
        with self.fx.ha.lock:
            self.fx.ha.states["switch.north_ac_mold_proof"] = {"entity_id": "switch.north_ac_mold_proof", "state": "on", "attributes": {}}
        self.fx.backend.caller = "小丽" if self.fx.reg.find_person("小丽") else self.fx.reg.find_person("p_fam").canonical_name
        r = self.fx.run(room="北卧", device="空调", action="off")
        self.assertTrue(r["ok"], r)
        self.assertIn("还在吹风", r["not_stopped_yet"])
        with self.fx.ha.lock:
            self.fx.ha.states["sensor.north_ac_mold_proof_remaining"] = {
                "entity_id": "sensor.north_ac_mold_proof_remaining", "state": "39.8", "attributes": {},
            }
        r = self.fx.tools.run("home_look", {"room": "北卧", "device": "空调"}, self.fx.entries)
        self.assertIn("约40分钟后自己停", r["devices"][0]["state"])

    def test_a_number_and_an_unknown_mode_are_two_orders(self) -> None:
        self.fx.backend.caller = self.fx.reg.find_person("p_fam").canonical_name
        r = self.fx.run(room="北卧", device="空调", action="set", number=25, mode="睡觉")
        self.assertEqual(self.fx.ha.states["climate.north_ac"]["attributes"]["temperature"], 25)
        self.assertTrue(any("没有“睡觉”" in m for m in r["not_done"]), r)

    def test_wind_louvre_and_temperature_go_in_one_order(self) -> None:
        with self.fx.ha.lock:
            self.fx.ha.states["climate.hall_ac"]["attributes"].update(
                fan_modes=["auto", "low", "medium", "high"], swing_modes=["Off", "Auto"], fan_mode="auto", swing_mode="Auto"
            )
            self.fx.ha.states["climate.hall_ac"]["state"] = "cool"
        now = lambda: self.fx.ha.states["climate.hall_ac"]["attributes"]
        r = self.fx.run(room="大厅", device="冷气", action="set", setting="temperature", number=22, wind="中", swing="固定")
        self.assertTrue(r["ok"], r)
        self.assertEqual((now()["temperature"], now()["fan_mode"], now()["swing_mode"]), (22, "medium", "Off"))
        for said, speed in ((1, "low"), (3, "high"), ("2号", "medium"), (0, "auto")):
            self.fx.run(room="大厅", device="冷气", action="set", wind=said)
            self.assertEqual(now()["fan_mode"], speed, said)
        for slot in ("number", "mode"):
            self.fx.run(room="大厅", device="冷气", action="set", wind="低")
            self.fx.run(room="大厅", device="冷气", action="set", setting="fan_speed", **{slot: "3"})
            self.assertEqual(now()["fan_mode"], "high", slot)
        r = self.fx.run(room="大厅", device="冷气", action="set", setting="temperature", number="24度")
        self.assertEqual(now()["temperature"], 24)
        shown = self.fx.tools.available()
        wind = next(t for t in shown if t["name"] == "home")["input_schema"]["properties"]["wind"]["description"]
        self.assertIn("0 自动、1 低、2 中、3 高；一共 3 档，3 最大，1 最小", wind)
        r = self.fx.run(room="大厅", device="冷气", action="set", wind="9号")
        self.assertIn("风速要填号码，只有：0 自动、1 低、2 中、3 高", r["error"])
        self.assertFalse(self.fx.run(room="大厅", device="冷气", action="set", swing="防霉")["ok"])

    def test_a_thing_in_another_room_is_asked_about_unless_it_is_the_callers(self) -> None:
        before = self.fx.ha.snapshot_states()
        for room in ("厨房", "地窖"):
            r = self.fx.run(room=room, device="书房台灯", action="on")
            self.assertIn("是不是指", r["missing"], room)
        self.assertEqual(self.fx.ha.changed_entities(before), set())
        eid = "switch.own_extractor"
        with self.fx.ha.lock:
            self.fx.ha.states[eid] = {"entity_id": eid, "state": "on", "attributes": {}}
        me = self.fx.reg.find_person(self.fx.backend.caller)
        self.fx.store.upsert_device(HomeDeviceRecord(eid, "switch", "厕所外面抽风机", (), "阿明浴室", "personal", me.person_id))
        r = self.fx.run(room="我", device="抽风机", action="off")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.fx.ha.states[eid]["state"], "off")
        self.assertTrue(self.fx.run(room="阿明浴室", device="抽风机", action="on")["ok"])

    def test_whose_rooms_a_person_may_use(self) -> None:
        self.fx.people.add_person("p_kid", "林小珊", "family", default_room="三楼朝南房间")
        self.fx.people.add_person("p_gf", "小美", "family")
        self.fx.store.upsert_device(HomeDeviceRecord("climate.north_ac", "climate", "冷气", (), "三楼朝南房间", "personal", "p_kid"))
        self.fx.people.set_room_access("p_fam", ["p_kid"])
        self.fx.people.set_room_access("p_gf", ["p_owner"])
        may = lambda who, room, device: (setattr(self.fx.backend, "caller", who), self.fx.run(action="on", room=room, device=device))[1]
        for room in ("三楼朝南房间", "三楼南房", "3楼南房", "散的房间", "Shan房", "小散房间", "南房"):
            r = may("小芳", room, "冷气")
            self.assertTrue(r["ok"], (room, r))
        self.assertIn("没有权限", may("小芳", "书房", "灯")["error"])
        self.assertTrue(may("小美", "书房", "灯")["ok"])
        self.assertTrue(may("小美", "大厅", "灯带")["ok"])
        for room in ("三楼南房", "散的房间"):  # closed to her, and said so
            self.assertIn("没有权限", may("小美", room, "冷气")["error"], room)
        self.assertIn("没有“车库”这个房间", may("小芳", "车库", "冷气")["error"])

    def test_a_wind_speed_for_an_aircon_that_is_off_turns_it_on(self) -> None:
        with self.fx.ha.lock:
            self.fx.ha.states["climate.hall_ac"]["state"] = "off"
        r = self.fx.run(room="大厅", device="冷气", action="set", wind=1)
        self.assertTrue(r["ok"], r)
        self.assertIn("已打开", str(r["done"]))
        self.assertNotEqual(self.fx.ha.snapshot_states()["climate.hall_ac"]["state"], "off")

    def test_a_persons_name_is_that_persons_own_room(self) -> None:
        self.fx.store.upsert_device(HomeDeviceRecord("light.up_guest", "light", "灯", (), "小芳房间", "shared"))
        self.fx.store.upsert_device(HomeDeviceRecord("light.up_hall", "light", "灯", (), "小芳浴室", "shared"))
        self.fx.people.update_person("p_fam", default_room="小芳房间")
        for i, room in enumerate(("小芳", "小芳的房间")):
            before = self.fx.ha.snapshot_states()
            r = self.fx.run(action="off" if i == 0 else "on", room=room, device="灯")
            self.assertTrue(r["ok"], r)
            self.assertEqual(self.fx.ha.changed_entities(before), {"light.up_guest"})

    def test_a_short_name_that_fits_two_rooms_is_asked_about(self) -> None:
        for eid, room in (("light.up_guest", "三楼朝南房间"), ("light.up_hall", "二楼朝南房间")):
            self.fx.store.upsert_device(HomeDeviceRecord(eid, "light", "灯", (), room, "shared"))
        before = self.fx.ha.snapshot_states()
        r = self.fx.run(action="off", room="南房", device="灯")
        self.assertIn("三楼朝南房间、二楼朝南房间", r["missing"])
        self.assertEqual(self.fx.ha.changed_entities(before), set())
        self.assertTrue(self.fx.run(action="off", room="二楼南房", device="灯")["ok"])
        self.assertEqual(self.fx.ha.changed_entities(before), {"light.up_hall"})

    def test_the_model_is_told_the_names_in_the_speakers_own_room(self) -> None:
        home = next(t for t in ButlerTools(self.fx.backend, lambda: NOW).available() if t["name"] == "home")
        own = [d for d in self.fx.backend.execute("home_lookup", {"limit": 99})["devices"] if d["room"] == self.fx.backend.default_room()]
        self.assertTrue(own)
        for device in own:
            self.assertIn(device["name"], home["context"])

    def test_agentscope_controller_passes_missing_candidates(self) -> None:
        answers = [
            ToolCallBlock(id="c1", name="home", input='{"whose": "没说", "room": "没说", "action": "on", "device": "大厅"}'),
            TextBlock(text="大厅有多个设备，您要开哪一个？"),
        ]
        seen: list[str] = []

        async def fake_call(model: Any, name: str, messages: list, *args: Any, **kw: Any) -> ChatResponse:
            seen.append("\n".join(m.model_dump_json() for m in messages))
            return ChatResponse(content=[answers.pop(0)], is_last=True, usage=ChatUsage(input_tokens=50, output_tokens=5, time=0.05))

        with patch.object(LocalModel, "_call_api", fake_call), patch.object(LocalModel, "intents", AsyncMock(return_value=[])), patch.object(LocalModel, "fill", return_value={}):
            core = AgentScopeController(
                ButlerConfig(model="scripted"), self.fx.backend, SessionStore(str(self.fx.db_path)), now_fn=lambda: NOW
            )
            trace = core.run("打开大厅", caller="阿明", chat_type="dm")
            core.close()
        self.assertIn("没有存", seen[1])
        self.assertIn("大厅顶灯", seen[1])
        self.assertEqual(trace.final_output, "大厅有多个设备，您要开哪一个？")


class TestJoin(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.fx = _HomeFixture(self.tmp.name)
        self.addCleanup(self.fx.close)

    def join(self, read: dict[str, Any], picked: list[str] | None = None, called: str = "", said: str = "", absent: str = "", **args: Any) -> dict[str, Any]:
        def fill(messages: Any, form: Any) -> dict[str, Any]:
            self.assertIsNotNone(picked, "nothing was to be asked")
            self.assertIn(said, messages[-1]["content"].replace(" ", ""))
            self.offered = form["properties"]["which"]["items"]["enum"]
            return {"called": called, "here": "名单里有" if picked else "名单里没有", "which": picked}

        return join(self.fx.backend, fill, said, lambda: {"things": [], "leave": [], "place": "", **read}, args, absent)

    def test_names_of_the_home_are_set_apart_also_as_heard(self) -> None:
        self.assertEqual(spaced(self.fx.backend, "关厨房灯"), "关 厨房灯")
        self.assertEqual(spaced(self.fx.backend, "开大厅等带"), "开 大厅等带")

    def test_the_copied_place_fills_in_what_the_form_left_out(self) -> None:
        self.assertEqual(self.join({"place": "大厅"}, picked=["大厅灯带"], room="没说", device="灯带")["room"], "大厅")

    def test_the_whole_sentence_chooses_on_the_list_of_that_room(self) -> None:
        args = self.join({}, picked=["大厅顶灯"], said="大厅上面那盏关掉", room="大厅", device="灯", action="off")
        self.assertEqual(args["device"], "大厅顶灯")
        self.assertNotIn("大厅空调", self.offered)  # a lamp was asked for

    def test_every_lamp_stays_the_kind(self) -> None:
        self.assertEqual(self.join({}, picked=["全部灯"], room="大厅", device="灯")["device"], "灯")

    def test_the_room_and_the_kind_are_every_lamp_there(self) -> None:
        args = self.join({}, picked=["大厅灯带"], called="大厅的灯", said="关掉大厅的灯", room="大厅", device="灯", action="off")
        self.assertEqual(args["device"], "灯")

    def test_a_sort_of_lamp_is_all_of_that_sort(self) -> None:
        pool = [{"entity_id": n, "name": f"{n}射灯", "room": "大厅", "seen_room": "大厅", "kind": "light"} for n in ("左边", "右边", "门口")]
        pick = lambda called, *which: _which(lambda m, f: {"called": called, "here": "名单里有", "which": list(which)}, pool, "", "关掉")[0]
        self.assertEqual(pick("大厅的射灯", "左边射灯", "门口射灯"), ["左边射灯", "右边射灯", "门口射灯"])
        self.assertEqual(pick("射灯", "左边射灯"), ["左边射灯"])
        self.assertEqual(pick("门口射灯", "门口射灯"), ["门口射灯"])

    def test_the_form_is_told_which_rooms_the_sentence_names(self) -> None:
        room = lambda said: (setattr(self.fx.backend, "current_goal", said), home_tool(self.fx.backend)["input_schema"]["properties"]["room"]["description"])[1]
        self.assertIn("「大厅」", room("大厅的灯开着吗"))
        self.assertNotIn("「大厅」", room("关大厅灯带"))  # that is the lamp's own name
        self.assertNotIn("这句话里的", room("关灯"))

    def test_one_of_a_kind_needs_no_question(self) -> None:
        self.assertEqual(self.join({}, room="大厅", device="冷气")["device"], "冷气")

    def test_a_name_of_that_very_room_needs_no_question(self) -> None:
        self.assertEqual(self.join({}, said="关大厅顶灯", room="大厅", device="大厅顶灯")["device"], "大厅顶灯")

    def test_a_lamp_the_home_has_not_does_not_become_every_lamp(self) -> None:
        args = self.join({}, picked=[], called="鱼缸的灯", said="关鱼缸的灯", room="大厅", device="灯", action="off")
        self.assertEqual(args["absent"], "鱼缸的灯")
        result = run_home(self.fx.backend, args)
        self.assertFalse(result["ok"])
        self.assertIn("大厅顶灯", result["error"])

    def test_nor_another_lamp_on_the_second_try(self) -> None:
        args = self.join({}, picked=[], called="鱼缸灯", said="关大厅的鱼缸灯", absent="鱼缸灯", room="大厅", device="大厅顶灯", action="off")
        self.assertEqual(args["absent"], "鱼缸灯")

    def test_a_wrong_place_is_no_reason_to_give_up(self) -> None:
        self.assertEqual(self.join({}, said="顶灯也关", room="客厅柜子", device="顶灯")["device"], "顶灯")

    def test_a_whole_name_in_the_sentence_is_that_device_wherever_it_is(self) -> None:
        self.assertEqual(self.join({}, said="关大厅顶灯", room="厨房", device="顶灯"), {"room": "没说", "device": "大厅顶灯"})

    def test_the_own_room_comes_before_a_plainer_name_elsewhere(self) -> None:
        plain = {"entity_id": "light.other", "name": "灯", "room": "厨房", "seen_room": "厨房", "kind": "light"}
        devices = [{**d, "seen_room": d["room"]} for d in self.fx.backend.execute("home_lookup", {"limit": 100})["devices"]]
        with patch("butler.agent_home._load_devices", return_value=([*devices, {**plain, "name": "顶灯"}], None, [])):
            args = self.join({}, picked=["大厅顶灯"], said="关顶灯", room="大厅", device="顶灯", action="off")
        self.assertEqual((args["room"], args["device"]), ("大厅", "大厅顶灯"))

    def test_a_room_that_was_said_is_not_left_for_a_name_elsewhere(self) -> None:
        self.assertEqual(self.join({}, said="厨房的大厅顶灯", room="厨房", device="顶灯", picked=[], called="大厅顶灯")["room"], "厨房")

    def test_a_translated_room_is_chosen_again_among_the_real_ones(self) -> None:
        args = self.join({"place": "大厅"}, picked=["大厅顶灯"], said="tutuplampuatas", room="厨房", device="灯")
        self.assertEqual((args["room"], args["device"]), ("大厅", "大厅顶灯"))

    def test_a_name_that_was_not_said_is_looked_up_again(self) -> None:
        args = self.join({"things": ["灯带"]}, picked=[], called="灯带", said="开灯带", room="厨房", device="厨房灯")
        self.assertEqual((args["room"], args["device"]), ("没说", "大厅灯带"))

    def test_only_a_place_keeps_the_thing_from_before(self) -> None:
        args = self.join({}, picked=["大厅顶灯", "大厅灯带"], called="大厅", said="大厅的", room="大厅", device="灯带")
        self.assertEqual(args["device"], "灯带")

    def test_a_written_out_rest_is_not_turned_into_the_one_to_keep(self) -> None:
        args = self.join({}, picked=["大厅窗帘"], called="窗帘", said="留窗帘就好，别的都关", room="大厅", device="大厅顶灯、大厅灯带", action="off")
        self.assertEqual(args["device"], "大厅顶灯、大厅灯带")

    def test_one_order_a_lamp_does_not_become_every_lamp(self) -> None:
        args = self.join({}, picked=["全部灯"], called="其他灯", said="除了灯带，其他灯都关", room="大厅", device="顶灯", action="off")
        self.assertEqual(args["device"], "大厅顶灯")

    def test_a_thing_the_form_lost_is_still_found(self) -> None:
        args = self.join({}, picked=["大厅顶灯", "大厅灯带"], called="顶灯和灯带", said="关大厅顶灯跟大厅灯带", room="大厅", device="顶灯", action="off")
        self.assertEqual(args["device"], "大厅顶灯、大厅灯带")

    def test_the_one_to_keep_is_not_the_one_to_switch(self) -> None:
        args = self.join({"things": ["大厅的顶灯"], "leave": []}, said="除了大厅的顶灯，其他灯都关", room="大厅", device="灯", keep="大厅顶灯", action="off")
        self.assertEqual(args["device"], "灯")

    def test_a_name_of_the_own_room_that_was_said_needs_no_question(self) -> None:
        self.assertEqual(self.join({}, said="关书房台灯和空调", room="没说", device="书房台灯")["device"], "书房台灯")

    def test_a_wider_order_does_not_undo_the_one_before_it(self) -> None:
        # 只留灯带，其他的灯关掉 came as 灯带 on, then 灯 off; the second look then took the strip for the thing to switch off.
        def fill(messages: Any, form: Any) -> dict[str, Any]:
            if "things" in form["properties"]:
                return {"things": ["大厅灯带", "灯"], "leave": ["大厅灯带"], "place": "大厅"}
            return {"called": "大厅灯带", "here": "名单里有", "which": ["大厅灯带"]}

        with self.fx.ha.lock:
            self.fx.ha.states["light.hall_strip"]["state"] = self.fx.ha.states["light.hall_ceiling"]["state"] = "on"
        tools = ButlerTools(self.fx.backend, lambda: NOW, fill=fill)
        self.fx.backend.current_goal = "大厅只留大厅灯带，其他的灯关掉"
        tools.run("home", {"room": "大厅", "device": "大厅灯带", "action": "on"}, {})
        result = tools.run("home", {"room": "大厅", "device": "灯", "action": "off"}, {})
        self.assertTrue(result["ok"], result)
        self.assertEqual([self.fx.ha.states[e]["state"] for e in ("light.hall_strip", "light.hall_ceiling")], ["on", "off"])

        self.fx.backend.current_goal = "大厅的灯都关掉"  # the next message starts afresh
        tools.run("home", {"room": "大厅", "device": "灯", "action": "off"}, {})
        self.assertEqual(self.fx.ha.states["light.hall_strip"]["state"], "off")

    def test_a_kind_and_one_of_it_in_one_slot(self) -> None:
        order = {"said": "关掉大厅所有的灯，除了灯带", "room": "大厅", "device": "灯、灯带", "action": "off"}
        args = self.join({"things": ["灯"], "leave": ["灯带"]}, picked=["大厅灯带"], **order)
        self.assertEqual((args["device"], args["keep"]), ("灯", "大厅灯带"))

    def test_a_lamp_nobody_has_does_not_stop_the_others(self) -> None:
        args = self.join({}, picked=["大厅灯带"], said="留空调就好，别的灯都关", room="大厅", device="吸顶灯、大厅顶灯、大厅灯带", action="off")
        self.assertNotIn("吸顶灯", args["device"])

    def test_a_lamp_forgotten_while_writing_them_out(self) -> None:
        args = self.join({"things": ["大厅和楼上的灯"]}, picked=["大厅顶灯", "楼上客卧灯"], said="大厅和楼上的灯都关掉", room="大厅、楼上", device="灯", action="off")
        self.assertEqual(args["device"], "大厅顶灯、楼上客卧灯")  # not sure that only the kind was said
        order = {"said": "大厅和楼上的灯都关掉", "room": "大厅、楼上", "device": "灯", "action": "off"}
        self.assertEqual(self.join({"things": ["灯"]}, picked=["大厅顶灯", "大厅灯带", "楼上客卧灯"], **order)["device"], "灯")
        # Two of four are a choice: 前排的灯 was copied as 灯 only.
        self.assertEqual(self.join({"things": ["灯"]}, picked=["大厅顶灯", "楼上客卧灯"], **order)["device"], "大厅顶灯、楼上客卧灯")

    def test_on_and_left_alone_at_once(self) -> None:
        before = self.fx.ha.snapshot_states()
        result = run_home(self.fx.backend, {"room": "大厅", "device": "大厅灯带", "action": "on", "keep": "大厅灯带"})
        self.assertTrue(result["ok"] and result["left_alone"], result)
        self.assertEqual(self.fx.ha.changed_entities(before), set())

    def test_the_second_look_does_not_replace_what_was_said(self) -> None:
        args = self.join({}, picked=["大厅顶灯"], called="大厅顶灯", said="大厅只开灯带", room="大厅", device="灯带", action="on")
        self.assertEqual(args["device"], "大厅灯带")

    def test_a_copied_place_that_was_not_said_is_none(self) -> None:
        fill = lambda messages, form: {"things": ["顶灯"], "leave": [], "place": "厨房"}
        self.assertEqual(copy_out(self.fx.backend, fill, "我要睡了，关顶灯")["place"], "")
        self.assertEqual(copy_out(self.fx.backend, fill, "关顶上的灯")["things"], [])

    def test_brightness_zero_is_off(self) -> None:
        with self.fx.ha.lock:
            self.fx.ha.states["light.hall_strip"]["state"] = "on"
        result = run_home(self.fx.backend, {"room": "大厅", "device": "大厅灯带", "action": "set", "setting": "brightness", "number": 0})
        self.assertEqual((result["ok"], self.fx.ha.states["light.hall_strip"]["state"]), (True, "off"), result)

    def test_what_stands_beside_the_thing_is_no_room(self) -> None:
        self.assertEqual(self.join({}, room="厨房灯", device="厨房灯"), {"room": "没说", "device": "厨房灯"})


class TestWholeHomeOrOwnRoom(unittest.TestCase):
    """家里的灯全部关掉 went dark only in the own room."""

    def _place(self, said: str, whole: bool, where: str, **form: Any) -> tuple[dict[str, Any], int]:
        asked: list[Any] = []

        def fill(messages: Any, shape: dict[str, Any]) -> dict[str, Any]:
            asked.append(shape)
            return {"whole": whole} if "whole" in shape["properties"] else {"where": where}

        return whole_or_own(fill, said, {"room": "没说", "device": "灯", "action": "off", **form}), len(asked)

    def test_the_whole_home_when_the_place_was_really_said(self) -> None:
        self.assertEqual(self._place("把家里的灯全部关掉", True, "家里")[0]["room"], "全家")

    def test_the_own_room_when_only_all_was_said(self) -> None:
        self.assertEqual(self._place("关掉全部的灯", True, "全屋")[0]["room"], "没说")

    def test_nothing_is_asked_about_an_order_that_is_clear(self) -> None:
        self.assertEqual(self._place("关灯", False, "")[0]["room"], "没说")
        self.assertEqual(self._place("大厅的灯关掉", True, "", room="大厅")[1], 0)
        self.assertEqual(self._place("关台灯", True, "", device="书房台灯")[1], 0)


class TestNumberAsSaid(unittest.TestCase):
    """45 degrees came as 16, the lowest there is, and was done without a word."""

    def _number(self, said: str, number: float, words: str, meant: float, **more: Any) -> tuple[Any, int]:
        asked: list[Any] = []

        def fill(messages: Any, form: Any) -> dict[str, Any]:
            asked.append(messages)
            return {"words": words, "number": meant}

        cooler = {"kind": "climate", "min_temp": 16, "max_temp": 30, "fan_modes": []}
        with patch("butler.agent_home._load_devices", return_value=([cooler], None, [])):
            args = as_ordered(None, fill, said, {"action": "set", "setting": "temperature", "number": number, **more})
        return args["number"], len(asked)

    def test_a_number_at_the_limit_that_nobody_said_gives_way_to_the_said_one(self) -> None:
        self.assertEqual(self._number("冷气开到45度", 16, "45度", 45), (45, 1))
        self.assertEqual(self._number("冷气开到四十五度", 30, "四十五度", 45), (45, 1))

    def test_a_number_worked_out_from_words_stays(self) -> None:
        self.assertEqual(self._number("冷气调到最低", 16, "最低", 0), (16, 1))
        self.assertEqual(self._number("冷气调到16度", 16, "", 0), (16, 0))
        self.assertEqual(self._number("冷气二十四度", 24, "", 0), (24, 0))
        self.assertEqual(self._number("冷气调高一点", 16, "", 0, action="up"), (16, 0))


if __name__ == "__main__":
    unittest.main()
