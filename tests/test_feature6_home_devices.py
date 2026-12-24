"""Comprehensive tests for Feature 6: Home Assistant REST client, allowlist, permissions, and live handlers."""

from __future__ import annotations

import copy
import csv
import io
import json
import logging
import re
import socket
import tempfile
import threading
import time
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from butler import admin, app
from butler.backend import LiveBackend
from butler.ha_client import (
    HAAuthError,
    HAClient,
    HAConnectionError,
    HAInvalidResponseError,
    HANotFoundError,
    HAServerError,
)
from butler.home_devices import (
    DeviceImportError,
    HomeDeviceRecord,
    HomeDeviceService,
    HomeDeviceStore,
    export_devices_csv,
    import_devices_csv,
    register_home_device_tools,
)
from butler.identity import PeopleStore, PersonRegistry

_LATIN_RE = re.compile(r"[A-Za-z]")
_TEST_TOKEN = "FAKE_LONG_LIVED_TOKEN_XYZ_987654321"


def _free_closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _default_ha_entities() -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Invented entities shaped like real Home Assistant 2026.11.2."""
    states: dict[str, dict[str, Any]] = {
        "light.hall_ceiling": {
            "entity_id": "light.hall_ceiling",
            "state": "off",
            "attributes": {
                "friendly_name": "大厅顶灯",
                "supported_color_modes": ["brightness"],
                "brightness": None,
            },
        },
        "light.kitchen_strip": {
            "entity_id": "light.kitchen_strip",
            "state": "on",
            "attributes": {
                "friendly_name": "厨房灯",
                "supported_color_modes": ["onoff"],
            },
        },
        "light.balcony_lamp": {
            "entity_id": "light.balcony_lamp",
            "state": "unavailable",
            "attributes": {
                "friendly_name": "阳台灯",
                "supported_color_modes": ["brightness"],
            },
        },
        "light.study_desk": {
            "entity_id": "light.study_desk",
            "state": "on",
            "attributes": {
                "friendly_name": "书房台灯",
                "supported_color_modes": ["brightness", "color_temp"],
                "brightness": 204,
                "color_temp_kelvin": 4000,
                "min_color_temp_kelvin": 2700,
                "max_color_temp_kelvin": 6500,
            },
        },
        "light.north_lamp": {
            "entity_id": "light.north_lamp",
            "state": "off",
            "attributes": {
                "friendly_name": "北卧床头灯",
                "supported_color_modes": ["onoff"],
            },
        },
        "climate.hall_ac": {
            "entity_id": "climate.hall_ac",
            "state": "cool",
            "attributes": {
                "friendly_name": "大厅空调",
                "hvac_modes": ["off", "cool", "dry", "fan_only"],
                "fan_modes": ["auto", "low", "medium", "high"],
                "swing_modes": ["Off", "Auto"],
                "min_temp": 16,
                "max_temp": 31,
                "target_temp_step": 1,
                "temperature": 25,
                "current_temperature": 26,
                "fan_mode": "medium",
                "swing_mode": "Off",
            },
        },
        "climate.study_ac": {
            "entity_id": "climate.study_ac",
            "state": "unavailable",
            "attributes": {
                "friendly_name": "书房空调",
                "hvac_modes": ["off", "cool", "dry", "fan_only"],
                "fan_modes": ["auto", "low", "medium", "high"],
                "swing_modes": ["Off", "Auto"],
                "min_temp": 16,
                "max_temp": 31,
                "target_temp_step": 1,
            },
        },
        "switch.hall_purifier": {
            "entity_id": "switch.hall_purifier",
            "state": "off",
            "attributes": {"friendly_name": "空气净化器"},
        },
        "switch.patio_pump": {
            "entity_id": "switch.patio_pump",
            "state": "off",
            "attributes": {"friendly_name": "院子水泵"},
        },
        "switch.hidden_setting": {
            "entity_id": "switch.hidden_setting",
            "state": "on",
            "attributes": {"friendly_name": "路由器指示灯设置"},
        },
        "fan.hall_fan": {
            "entity_id": "fan.hall_fan",
            "state": "off",
            "attributes": {"friendly_name": "大厅风扇"},
        },
        "cover.hall_curtain": {
            "entity_id": "cover.hall_curtain",
            "state": "closed",
            "attributes": {"friendly_name": "大厅窗帘", "current_position": 0},
        },
        "lock.front_door": {
            "entity_id": "lock.front_door",
            "state": "locked",
            "attributes": {"friendly_name": "大门锁"},
        },
        "sensor.hall_temp": {
            "entity_id": "sensor.hall_temp",
            "state": "26.5",
            "attributes": {"friendly_name": "大厅温度传感器"},
        },
    }
    areas = {
        "light.hall_ceiling": "大厅",
        "light.kitchen_strip": "厨房",
        "light.balcony_lamp": "阳台",
        "light.study_desk": "书房",
        "light.north_lamp": "北卧",
        "climate.hall_ac": "大厅",
        "climate.study_ac": "书房",
        "switch.hall_purifier": "大厅",
        "switch.patio_pump": "院子",
        "switch.hidden_setting": "大厅",
        "fan.hall_fan": "大厅",
        "cover.hall_curtain": "大厅",
        "lock.front_door": "玄关",
        "sensor.hall_temp": "大厅",
    }
    return states, areas


class _FakeHAServer:
    """Real HTTP fake Home Assistant server for tests."""

    def __init__(self, token: str = _TEST_TOKEN) -> None:
        self.token = token
        self.lock = threading.Lock()
        self.states, self.areas = _default_ha_entities()
        self.service_calls: list[dict[str, Any]] = []
        self.delayed_entities: dict[str, float] = {}
        self.silent_entities: set[str] = set()
        self.fail_entities: dict[str, int] = {}
        self.force_non_json_paths: set[str] = set()
        self.force_global_status: int | None = None
        self.pending_timers: list[threading.Timer] = []

        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def _write_raw(self, code: int, body: str, content_type: str = "application/json; charset=utf-8") -> None:
                raw = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _write_json(self, code: int, obj: Any) -> None:
                self._write_raw(code, json.dumps(obj, ensure_ascii=False))

            def _check_auth(self) -> bool:
                auth = self.headers.get("Authorization") or ""
                if auth != f"Bearer {parent.token}":
                    self._write_json(401, {"message": "401: Unauthorized"})
                    return False
                return True

            def _check_faults(self, path: str) -> bool:
                with parent.lock:
                    gstat = parent.force_global_status
                    non_json = path in parent.force_non_json_paths
                if gstat is not None:
                    self._write_json(gstat, {"message": f"forced {gstat}"})
                    return True
                if non_json:
                    self._write_raw(200, "<html><body>not json</body></html>", "text/html")
                    return True
                return False

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                if self._check_faults(path):
                    return
                if path == "/api/states":
                    with parent.lock:
                        payload = [copy.deepcopy(v) for v in parent.states.values()]
                    self._write_json(200, payload)
                    return
                if path.startswith("/api/states/"):
                    eid = urllib.parse.unquote(path[len("/api/states/") :]).lower()
                    with parent.lock:
                        st = copy.deepcopy(parent.states.get(eid))
                    if st is None:
                        self._write_json(404, {"message": "Entity not found."})
                        return
                    self._write_json(200, st)
                    return
                self._write_json(404, {"message": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                length = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                try:
                    data = json.loads(raw_body) if raw_body else {}
                except json.JSONDecodeError:
                    self._write_json(400, {"message": "invalid json"})
                    return
                if self._check_faults(path):
                    return
                if path == "/api/template":
                    with parent.lock:
                        pairs = [[eid, area] for eid, area in parent.areas.items()]
                    self._write_raw(200, json.dumps(pairs, ensure_ascii=False), "text/plain; charset=utf-8")
                    return
                if path.startswith("/api/services/"):
                    parts = path.split("/")
                    if len(parts) != 5:
                        self._write_json(404, {"message": "invalid service path"})
                        return
                    domain, service = parts[3], parts[4]
                    eid = str(data.get("entity_id") or "").lower()
                    with parent.lock:
                        parent.service_calls.append({"domain": domain, "service": service, "data": copy.deepcopy(data)})
                        fail_code = parent.fail_entities.get(eid)
                        silent = eid in parent.silent_entities
                        delay = parent.delayed_entities.get(eid, 0.0)
                    if fail_code is not None:
                        self._write_json(fail_code, {"message": f"failed {fail_code}"})
                        return
                    if not silent:
                        if delay > 0:
                            timer = threading.Timer(delay, parent.apply_service_locked, args=(domain, service, data))
                            timer.daemon = True
                            with parent.lock:
                                parent.pending_timers.append(timer)
                            timer.start()
                        else:
                            parent.apply_service_locked(domain, service, data)
                    with parent.lock:
                        updated = copy.deepcopy(parent.states.get(eid))
                    self._write_json(200, [updated] if updated else [])
                    return
                self._write_json(404, {"message": "not found"})

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def apply_service_locked(self, domain: str, service: str, data: dict[str, Any]) -> None:
        eid = str(data.get("entity_id") or "").lower()
        with self.lock:
            st = self.states.get(eid)
            if st is None:
                return
            attrs = st.setdefault("attributes", {})
            full = f"{domain}.{service}"
            if full == "light.turn_on":
                if "brightness_pct" in data and float(data["brightness_pct"]) == 0:
                    st["state"] = "off"
                    attrs["brightness"] = None
                else:
                    st["state"] = "on"
                    if "brightness_pct" in data:
                        attrs["brightness"] = int(round(float(data["brightness_pct"]) * 255.0 / 100.0))
                    elif "brightness" in attrs and attrs["brightness"] is None:
                        attrs["brightness"] = 255
                    if "color_temp_kelvin" in data:
                        attrs["color_temp_kelvin"] = int(round(float(data["color_temp_kelvin"])))
                    if "effect" in data:
                        attrs["effect"] = str(data["effect"])
            elif full == "light.turn_off":
                st["state"] = "off"
                if "brightness" in attrs:
                    attrs["brightness"] = None
            elif full == "light.toggle":
                if st["state"] == "on":
                    st["state"] = "off"
                    if "brightness" in attrs:
                        attrs["brightness"] = None
                else:
                    st["state"] = "on"
                    if "brightness" in attrs and attrs["brightness"] is None:
                        attrs["brightness"] = 255
            elif full in ("switch.turn_on", "fan.turn_on"):
                st["state"] = "on"
            elif full in ("switch.turn_off", "fan.turn_off"):
                st["state"] = "off"
            elif full == "cover.open_cover":
                st["state"] = "open"
                attrs["current_position"] = 100
            elif full == "cover.close_cover":
                st["state"] = "closed"
                attrs["current_position"] = 0
            elif full == "cover.set_cover_position":
                pos = int(round(float(data["position"])))
                attrs["current_position"] = pos
                st["state"] = "closed" if pos == 0 else "open"
            elif full == "climate.turn_on":
                if st["state"] == "off":
                    st["state"] = "cool"
            elif full == "climate.turn_off":
                st["state"] = "off"
            elif full == "climate.set_hvac_mode":
                st["state"] = str(data["hvac_mode"])
            elif full == "climate.set_temperature":
                attrs["temperature"] = float(data["temperature"])
            elif full == "climate.set_fan_mode":
                attrs["fan_mode"] = str(data["fan_mode"])
            elif full == "climate.set_swing_mode":
                attrs["swing_mode"] = str(data["swing_mode"])
            elif full == "climate.set_preset_mode":
                attrs["preset_mode"] = str(data["preset_mode"])

    def snapshot_states(self) -> dict[str, dict[str, Any]]:
        with self.lock:
            return copy.deepcopy(self.states)

    def changed_entities(self, before: dict[str, dict[str, Any]]) -> set[str]:
        after = self.snapshot_states()
        return {eid for eid in set(before) | set(after) if before.get(eid) != after.get(eid)}

    def clear_calls(self) -> None:
        with self.lock:
            self.service_calls.clear()

    def close(self) -> None:
        with self.lock:
            timers = list(self.pending_timers)
            self.pending_timers.clear()
        for t in timers:
            t.cancel()
        for t in timers:
            t.join(timeout=1.0)
        self.server.shutdown()
        self.thread.join(timeout=5.0)
        self.server.server_close()


def _seed_household(db_path: Path) -> tuple[PeopleStore, PersonRegistry, HomeDeviceStore]:
    people = PeopleStore(db_path)
    people.add_person("p_owner", "阿明", "owner", default_room="书房")
    people.add_person("p_fam", "小芳", "family", default_room="北卧")
    people.add_person("p_sec", "老陈", "security")
    reg = PersonRegistry(people_store=people, sqlite_path=db_path)
    devs = HomeDeviceStore(db_path)
    for rec in (
        HomeDeviceRecord("light.hall_ceiling", "light", "大厅顶灯", ("客厅主灯",), "大厅", "shared"),
        HomeDeviceRecord("light.kitchen_strip", "light", "厨房灯", (), "厨房", "shared"),
        HomeDeviceRecord("light.balcony_lamp", "light", "阳台灯", (), "阳台", "shared"),
        HomeDeviceRecord("light.study_desk", "light", "书房台灯", (), "书房", "personal", "p_owner"),
        HomeDeviceRecord("light.north_lamp", "light", "北卧床头灯", (), "北卧", "personal", "p_fam"),
        HomeDeviceRecord("climate.hall_ac", "climate", "大厅空调", ("大厅冷气",), "大厅", "shared"),
        HomeDeviceRecord("climate.study_ac", "climate", "书房空调", (), "书房", "personal", "p_owner"),
        HomeDeviceRecord("switch.hall_purifier", "switch", "空气净化器", (), "大厅", "shared"),
        HomeDeviceRecord("switch.patio_pump", "switch", "院子水泵", (), "院子", "shared"),
        HomeDeviceRecord("fan.hall_fan", "fan", "大厅风扇", (), "大厅", "shared"),
        HomeDeviceRecord("cover.hall_curtain", "cover", "大厅窗帘", (), "大厅", "shared"),
    ):
        devs.upsert_device(rec)
    return people, reg, devs


def _run_admin(args: list[str], env: dict[str, str] | None = None) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = admin.main(args, env=env if env is not None else {}, env_file=Path("nonexistent.env"))
    return code, out.getvalue(), err.getvalue()


class TestHAClient(unittest.TestCase):
    def setUp(self) -> None:
        self.ha = _FakeHAServer()
        self.addCleanup(self.ha.close)
        self.client = HAClient(self.ha.base_url, _TEST_TOKEN, timeout=2.0)

    def test_token_never_in_repr_str_or_errors(self) -> None:
        self.assertNotIn(_TEST_TOKEN, repr(self.client))
        self.assertNotIn(_TEST_TOKEN, str(self.client))
        bad_client = HAClient(self.ha.base_url, "SUPER_SECRET_BAD_TOKEN_111", timeout=2.0)
        with self.assertRaises(HAAuthError) as ctx:
            bad_client.get_states()
        self.assertNotIn("SUPER_SECRET_BAD_TOKEN_111", str(ctx.exception))
        self.assertNotIn("SUPER_SECRET_BAD_TOKEN_111", repr(bad_client))

    def test_states_single_state_areas_and_call_service(self) -> None:
        all_states = self.client.get_states()
        self.assertTrue(any(s["entity_id"] == "climate.hall_ac" for s in all_states))
        one = self.client.get_state("light.hall_ceiling")
        self.assertEqual(one["state"], "off")
        self.assertIsNone(one["attributes"]["brightness"])
        with self.assertRaises(HANotFoundError):
            self.client.get_state("light.does_not_exist")

        areas = self.client.get_entity_areas(["light.hall_ceiling", "climate.hall_ac"])
        self.assertEqual(areas, {"light.hall_ceiling": "大厅", "climate.hall_ac": "大厅"})

        self.client.call_service("light", "turn_on", {"entity_id": "light.hall_ceiling", "brightness_pct": 50})
        after = self.client.get_state("light.hall_ceiling")
        self.assertEqual(after["state"], "on")
        self.assertEqual(after["attributes"]["brightness"], 128)

    def test_server_down_non_json_and_http_500(self) -> None:
        dead_port = _free_closed_port()
        dead = HAClient(f"http://127.0.0.1:{dead_port}", _TEST_TOKEN, timeout=1.0)
        with self.assertRaises(HAConnectionError) as conn_ctx:
            dead.get_states()
        self.assertNotIn(_TEST_TOKEN, str(conn_ctx.exception))

        self.ha.force_non_json_paths.add("/api/states")
        with self.assertRaises(HAInvalidResponseError):
            self.client.get_states()
        self.ha.force_non_json_paths.clear()

        self.ha.force_non_json_paths.add("/api/services/light/turn_on")
        with self.assertRaises(HAInvalidResponseError):
            self.client.call_service("light", "turn_on", {"entity_id": "light.hall_ceiling"})
        self.ha.force_non_json_paths.clear()

        self.ha.force_global_status = 500
        with self.assertRaises(HAServerError):
            self.client.get_states()


class TestHomeLookupAndControl(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "butler.db"
        self.ha = _FakeHAServer()
        self.addCleanup(self.ha.close)
        self.people, self.reg, self.store = _seed_household(self.db_path)
        self.addCleanup(self.people.close)
        self.addCleanup(self.reg.close)
        self.addCleanup(self.store.close)
        self.ha_client = HAClient(self.ha.base_url, _TEST_TOKEN, timeout=2.0)
        self.backend = LiveBackend(caller="阿明", person_registry=self.reg)
        self.service = HomeDeviceService(
            ha_client=self.ha_client,
            device_store=self.store,
            backend=self.backend,
            confirm_timeout_seconds=0.5,
            poll_interval_seconds=0.04,
        )
        register_home_device_tools(self.backend, self.service)

    def _assert_chinese_only(self, text: str) -> None:
        self.assertTrue(text)
        self.assertIsNone(_LATIN_RE.search(text), f"expected plain Chinese, got: {text!r}")

    def test_lookup_shapes_offline_and_unlisted_invisible(self) -> None:
        res = self.backend.execute("home_lookup", {"room": "大厅"})
        self.assertIs(res["ok"], True)
        by_id = {d["entity_id"]: d for d in res["devices"]}
        self.assertNotIn("switch.hidden_setting", by_id)
        self.assertNotIn("lock.front_door", by_id)
        self.assertNotIn("sensor.hall_temp", by_id)

        hall_light = by_id["light.hall_ceiling"]
        self.assertEqual(hall_light["state"], "off")
        self.assertNotIn("brightness_pct", hall_light)
        self.assertIn("brightness_pct", hall_light["supported_services"]["light.turn_on"])

        ac = by_id["climate.hall_ac"]
        self.assertEqual(ac["state"], "cool")
        self.assertEqual(ac["swing_modes"], ["Off", "Auto"])
        self.assertEqual(ac["fan_modes"], ["auto", "low", "medium", "high"])
        self.assertEqual(ac["temperature"], 25)

        kitchen = self.backend.execute("home_lookup", {"room": "厨房"})
        k_light = kitchen["devices"][0]
        self.assertNotIn("brightness_pct", k_light["supported_services"]["light.turn_on"])

        balcony = self.backend.execute("home_lookup", {"room": "阳台"})
        b_light = balcony["devices"][0]
        self.assertEqual(b_light["state"], "offline")
        self.assertNotEqual(b_light["state"], "off")
        self.assertIs(b_light.get("available"), False)

        study = self.backend.execute("home_lookup", {"room": "书房"})
        study_ac = {d["entity_id"]: d for d in study["devices"]}["climate.study_ac"]
        self.assertEqual(study_ac["state"], "offline")
        self.assertNotIn("temperature", study_ac)

    def test_lookup_permissions_all_roles(self) -> None:
        # Owner sees everyone's rooms.
        self.backend.caller = "阿明"
        res_owner = self.backend.execute("home_lookup", {"room": "北卧"})
        self.assertEqual([d["entity_id"] for d in res_owner["devices"]], ["light.north_lamp"])

        # Family sees shared + own room, learns only no permission for owner's room (never state).
        self.backend.caller = "小芳"
        res_own = self.backend.execute("home_lookup", {"room": "北卧"})
        self.assertEqual([d["entity_id"] for d in res_own["devices"]], ["light.north_lamp"])
        res_other = self.backend.execute("home_lookup", {"room": "书房"})
        self.assertIs(res_other["ok"], True)
        self.assertEqual(res_other["devices"], [])
        self.assertIn("权限", res_other.get("note", ""))
        self.assertNotIn("state", res_other)
        self.assertNotIn("light.study_desk", json.dumps(res_other, ensure_ascii=False))
        self.assertNotIn("书房台灯", json.dumps(res_other, ensure_ascii=False))
        self.assertNotIn("200", json.dumps(res_other, ensure_ascii=False))

        # All-devices lookup for family never lists owner's devices.
        res_all = self.backend.execute("home_lookup", {})
        eids_all = {d["entity_id"] for d in res_all["devices"]}
        self.assertNotIn("light.study_desk", eids_all)
        self.assertNotIn("climate.study_ac", eids_all)

        # Security and unknown get denied with zero device info.
        for caller in ("老陈", "陌生人"):
            with self.subTest(caller=caller):
                self.backend.caller = caller
                res = self.backend.execute("home_lookup", {"room": "大厅"})
                self.assertIs(res["ok"], False)
                self.assertEqual(res["status"], "no_permission")
                self._assert_chinese_only(res["error"])
                self.assertNotIn("devices", res)

    def test_lookup_ha_failures_are_customer_safe(self) -> None:
        bad_client = HAClient(self.ha.base_url, "WRONG_TOKEN_SECRET", timeout=1.5)
        bad_svc = HomeDeviceService(ha_client=bad_client, device_store=self.store, backend=self.backend)
        res_auth = bad_svc.handle_home_lookup({"room": "大厅"})
        self.assertIs(res_auth["ok"], False)
        self.assertNotIn("WRONG_TOKEN_SECRET", json.dumps(res_auth))
        self._assert_chinese_only(res_auth["error"])

        self.ha.force_non_json_paths.add("/api/states")
        res_html = self.backend.execute("home_lookup", {"room": "大厅"})
        self.ha.force_non_json_paths.clear()
        self.assertIs(res_html["ok"], False)
        self._assert_chinese_only(res_html["error"])

        dead = HAClient(f"http://127.0.0.1:{_free_closed_port()}", _TEST_TOKEN, timeout=1.0)
        dead_svc = HomeDeviceService(ha_client=dead, device_store=self.store, backend=self.backend)
        res_down = dead_svc.handle_home_lookup({"room": "大厅"})
        self.assertIs(res_down["ok"], False)
        self._assert_chinese_only(res_down["error"])

    def test_control_success_each_domain_and_no_collateral_change(self) -> None:
        cases = [
            ({"entity_id": "light.hall_ceiling", "service": "light.turn_on", "data": {"brightness_pct": 50}}, {"light.hall_ceiling"}),
            ({"entity_id": "light.kitchen_strip", "service": "light.turn_off"}, {"light.kitchen_strip"}),
            ({"entity_id": "light.kitchen_strip", "service": "light.toggle"}, {"light.kitchen_strip"}),
            ({"entity_id": "climate.hall_ac", "service": "climate.set_hvac_mode", "data": {"hvac_mode": "dry"}}, {"climate.hall_ac"}),
            ({"entity_id": "climate.hall_ac", "service": "climate.set_temperature", "data": {"temperature": 26}}, {"climate.hall_ac"}),
            ({"entity_id": "climate.hall_ac", "service": "climate.set_fan_mode", "data": {"fan_mode": "high"}}, {"climate.hall_ac"}),
            ({"entity_id": "climate.hall_ac", "service": "climate.set_swing_mode", "data": {"swing_mode": "Auto"}}, {"climate.hall_ac"}),
            ({"entity_id": "switch.hall_purifier", "service": "switch.turn_on"}, {"switch.hall_purifier"}),
            ({"entity_id": "fan.hall_fan", "service": "fan.turn_on"}, {"fan.hall_fan"}),
            ({"entity_id": "cover.hall_curtain", "service": "cover.set_cover_position", "data": {"position": 60}}, {"cover.hall_curtain"}),
        ]
        for tgt, expected in cases:
            with self.subTest(target=tgt):
                before = self.ha.snapshot_states()
                res = self.backend.execute("home_control", {"targets": [tgt]})
                self.assertIs(res["ok"], True, msg=res)
                self.assertEqual(res["controlled"][0]["outcome"], "done")
                self.assertEqual(self.ha.changed_entities(before), expected)

    def test_control_already_so_sends_nothing(self) -> None:
        self.ha.clear_calls()
        before = self.ha.snapshot_states()
        res = self.backend.execute(
            "home_control",
            {"targets": [{"entity_id": "light.kitchen_strip", "service": "light.turn_on"}]},
        )
        self.assertIs(res["ok"], True)
        self.assertEqual(res["controlled"][0]["outcome"], "already")
        self.assertEqual(self.ha.service_calls, [])
        self.assertEqual(self.ha.changed_entities(before), set())

    def test_control_reacts_late_and_logs_elapsed(self) -> None:
        self.ha.delayed_entities["switch.hall_purifier"] = 0.14
        before = self.ha.snapshot_states()
        with self.assertLogs("butler.home_devices", level="INFO") as logs:
            res = self.backend.execute(
                "home_control",
                {"targets": [{"entity_id": "switch.hall_purifier", "service": "switch.turn_on"}]},
            )
        self.assertIs(res["ok"], True)
        self.assertEqual(res["controlled"][0]["outcome"], "done")
        self.assertGreaterEqual(res["controlled"][0]["elapsed_seconds"], 0.1)
        self.assertTrue(any("elapsed=" in line for line in logs.output))
        self.assertEqual(self.ha.changed_entities(before), {"switch.hall_purifier"})

    def test_control_accepted_but_no_reaction_returns_unconfirmed(self) -> None:
        self.ha.silent_entities.add("switch.patio_pump")
        before = self.ha.snapshot_states()
        res = self.backend.execute(
            "home_control",
            {"targets": [{"entity_id": "switch.patio_pump", "service": "switch.turn_on"}]},
        )
        self.assertIs(res["ok"], False)
        self.assertEqual(res["status"], "unconfirmed")
        self.assertEqual(res["controlled"], [])
        self.assertEqual(res["failed"][0]["outcome"], "unconfirmed")
        self._assert_chinese_only(res["error"])
        self.assertEqual(self.ha.changed_entities(before), set())

    def test_control_without_an_answer_is_judged_by_the_device_state(self) -> None:
        from unittest import mock

        from butler.ha_client import HAConnectionError

        client = self.service.ha_client
        real_call = client.call_service

        def arrives_but_no_answer(*args):
            real_call(*args)
            raise HAConnectionError("timed out")

        args = {"targets": [{"entity_id": "light.kitchen_strip", "service": "light.turn_off"}]}
        with mock.patch.object(client, "call_service", arrives_but_no_answer):
            self.assertTrue(self.backend.execute("home_control", args)["ok"])
        with mock.patch.object(client, "call_service", side_effect=HAConnectionError("timed out")):
            lost = self.backend.execute(
                "home_control", {"targets": [{"entity_id": "light.kitchen_strip", "service": "light.turn_on"}]}
            )
        self.assertFalse(lost["ok"])
        self.assertEqual(lost["failed"][0]["outcome"], "unconfirmed")

    def test_control_offline_sends_nothing(self) -> None:
        self.ha.clear_calls()
        before = self.ha.snapshot_states()
        res = self.backend.execute(
            "home_control",
            {"targets": [{"entity_id": "light.balcony_lamp", "service": "light.turn_on"}]},
        )
        self.assertIs(res["ok"], False)
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["failed"][0]["outcome"], "offline")
        self.assertEqual(self.ha.service_calls, [])
        self.assertEqual(self.ha.changed_entities(before), set())

    def test_control_three_targets_one_fails_and_runs_concurrently(self) -> None:
        self.ha.delayed_entities["light.hall_ceiling"] = 0.15
        self.ha.delayed_entities["switch.hall_purifier"] = 0.15
        self.ha.fail_entities["fan.hall_fan"] = 500
        before = self.ha.snapshot_states()
        t0 = time.monotonic()
        res = self.backend.execute(
            "home_control",
            {
                "targets": [
                    {"entity_id": "light.hall_ceiling", "service": "light.turn_on"},
                    {"entity_id": "switch.hall_purifier", "service": "switch.turn_on"},
                    {"entity_id": "fan.hall_fan", "service": "fan.turn_on"},
                ]
            },
        )
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.45, f"expected concurrent execution, took {elapsed:.3f}s")
        self.assertIs(res["ok"], False)
        self.assertEqual(res["status"], "partial")
        self.assertEqual(len(res["controlled"]), 2)
        self.assertEqual(len(res["failed"]), 1)
        self.assertEqual(res["failed"][0]["outcome"], "failed")
        self._assert_chinese_only(res["error"])
        self.assertEqual(self.ha.changed_entities(before), {"light.hall_ceiling", "switch.hall_purifier"})

    def test_control_one_forbidden_among_three_sends_nothing_at_all(self) -> None:
        self.backend.caller = "小芳"
        self.ha.clear_calls()
        before = self.ha.snapshot_states()
        res = self.backend.execute(
            "home_control",
            {
                "targets": [
                    {"entity_id": "light.hall_ceiling", "service": "light.turn_on"},
                    {"entity_id": "switch.hall_purifier", "service": "switch.turn_on"},
                    {"entity_id": "light.study_desk", "service": "light.turn_off"},
                ]
            },
        )
        self.assertIs(res["ok"], False)
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["controlled"], [])
        self.assertEqual(res["failed"][0]["outcome"], "denied")
        self.assertEqual(self.ha.service_calls, [])
        self.assertEqual(self.ha.changed_entities(before), set())

    def test_control_invented_unlisted_and_out_of_range_send_nothing(self) -> None:
        for bad_targets in (
            [{"entity_id": "light.invented_lamp", "service": "light.turn_on"}],
            [{"entity_id": "switch.hidden_setting", "service": "switch.turn_off"}],
            [
                {"entity_id": "light.hall_ceiling", "service": "light.turn_on"},
                {"entity_id": "climate.hall_ac", "service": "climate.set_temperature", "data": {"temperature": 40}},
            ],
            [
                {"entity_id": "light.hall_ceiling", "service": "light.turn_on"},
                {"entity_id": "light.kitchen_strip", "service": "light.turn_on", "data": {"brightness_pct": 50}},
            ],
        ):
            with self.subTest(targets=bad_targets):
                self.ha.clear_calls()
                before = self.ha.snapshot_states()
                res = self.backend.execute("home_control", {"targets": bad_targets})
                self.assertIs(res["ok"], False)
                self.assertEqual(self.ha.service_calls, [])
                self.assertEqual(self.ha.changed_entities(before), set())

    def test_control_roles_security_and_unknown(self) -> None:
        for caller in ("老陈", "陌生人"):
            with self.subTest(caller=caller):
                self.backend.caller = caller
                self.ha.clear_calls()
                res = self.backend.execute(
                    "home_control",
                    {"targets": [{"entity_id": "light.hall_ceiling", "service": "light.turn_on"}]},
                )
                self.assertIs(res["ok"], False)
                self.assertEqual(self.ha.service_calls, [])
                self.assertEqual(res["status"], "no_permission")

    def test_control_wrong_token_server_down_non_json(self) -> None:
        bad_client = HAClient(self.ha.base_url, "SECRET_TOKEN_FAIL_999", timeout=1.5)
        bad_svc = HomeDeviceService(ha_client=bad_client, device_store=self.store, backend=self.backend)
        res_auth = bad_svc.handle_home_control(
            {"targets": [{"entity_id": "light.hall_ceiling", "service": "light.turn_on"}]}
        )
        self.assertIs(res_auth["ok"], False)
        self.assertNotIn("SECRET_TOKEN_FAIL_999", json.dumps(res_auth))
        self._assert_chinese_only(res_auth["error"])

        self.ha.force_non_json_paths.add("/api/services/switch/turn_on")
        res_html = self.backend.execute(
            "home_control",
            {"targets": [{"entity_id": "switch.hall_purifier", "service": "switch.turn_on"}]},
        )
        self.ha.force_non_json_paths.clear()
        self.assertIs(res_html["ok"], False)
        self._assert_chinese_only(res_html["error"])

        dead = HAClient(f"http://127.0.0.1:{_free_closed_port()}", _TEST_TOKEN, timeout=1.0)
        dead_svc = HomeDeviceService(ha_client=dead, device_store=self.store, backend=self.backend)
        res_down = dead_svc.handle_home_control(
            {"targets": [{"entity_id": "light.hall_ceiling", "service": "light.turn_on"}]}
        )
        self.assertIs(res_down["ok"], False)
        self._assert_chinese_only(res_down["error"])


class TestSanitizeErrorResultWithLists(unittest.TestCase):
    def test_passes_controlled_and_failed_with_customer_safe_text_only(self) -> None:
        backend = LiveBackend()

        def handler(args: dict[str, Any]) -> dict[str, Any]:
            return {
                "ok": False,
                "status": "partial",
                "error": "大厅顶灯已打开；院子水泵操作失败。",
                "controlled": [
                    {
                        "entity_id": "light.hall_ceiling",
                        "name": "大厅顶灯",
                        "room": "大厅",
                        "outcome": "done",
                        "message": "大厅顶灯已操作完成",
                        "internal": "http://secret.local",
                    }
                ],
                "failed": [
                    {
                        "entity_id": "switch.patio_pump",
                        "name": "bad_english_name",
                        "room": "院子",
                        "outcome": "unconfirmed",
                        "message": "HTTP 500 traceback secret_token",
                    }
                ],
            }

        backend.register("home_control", handler, readback=lambda a, r: True)
        res = backend.execute("home_control", {"targets": []})
        self.assertIs(res["ok"], False)
        self.assertEqual(res["status"], "partial")
        self.assertEqual(len(res["controlled"]), 1)
        self.assertEqual(res["controlled"][0]["name"], "大厅顶灯")
        self.assertNotIn("entity_id", res["controlled"][0])
        self.assertNotIn("internal", res["controlled"][0])
        self.assertEqual(len(res["failed"]), 1)
        self.assertNotIn("name", res["failed"][0])
        self.assertNotIn("entity_id", res["failed"][0])
        self.assertNotIn("secret_token", json.dumps(res, ensure_ascii=False))
        self.assertIsNone(_LATIN_RE.search(res["failed"][0]["message"]))


class TestAdminDevicesCSV(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "butler.db"
        self.ha = _FakeHAServer()
        self.addCleanup(self.ha.close)
        self.people, self.reg, self.store = _seed_household(self.db_path)
        self.addCleanup(self.people.close)
        self.addCleanup(self.reg.close)
        self.addCleanup(self.store.close)
        self.env = {"HA_URL": self.ha.base_url, "HA_TOKEN": _TEST_TOKEN}

    def test_export_utf8_bom_and_import_valid_and_excel_gbk(self) -> None:
        out_csv = Path(self.tmp.name) / "devices.csv"
        code, stdout, stderr = _run_admin(["--db", str(self.db_path), "devices", "export", str(out_csv)], env=self.env)
        self.assertEqual(code, 0, stderr)
        raw = out_csv.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "exported CSV must start with UTF-8 BOM")

        rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline="")))
        by_id = {r["entity_id"]: r for r in rows}
        self.assertIn("light.hall_ceiling", by_id)
        self.assertIn("switch.hidden_setting", by_id)
        self.assertNotIn("lock.front_door", by_id)
        self.assertNotIn("sensor.hall_temp", by_id)
        # Existing DB device is pre-filled; new HA candidate has empty allowed.
        self.assertEqual(by_id["light.hall_ceiling"]["allowed"], "yes")
        self.assertEqual(by_id["light.hall_ceiling"]["owner"], "shared")
        self.assertEqual(by_id["light.study_desk"]["owner"], "p_owner")
        self.assertEqual(by_id["switch.hidden_setting"]["allowed"], "")
        self.assertEqual(by_id["switch.hidden_setting"]["room"], "大厅")

        # Excel-saved GB18030 + CRLF + Chinese values.
        excel_csv = Path(self.tmp.name) / "excel_gbk.csv"
        excel_text = (
            "entity_id,name,aliases,room,state,allowed,owner\r\n"
            "light.hall_ceiling,大厅顶灯,主灯/大灯,大厅,off,是,共享\r\n"
            "light.north_lamp,北卧灯,,北卧,off,是,小芳\r\n"
            "switch.hidden_setting,忽略开关,,大厅,on,,\r\n"
        )
        excel_csv.write_bytes(excel_text.encode("gb18030"))
        code_imp, stdout_imp, stderr_imp = _run_admin(["--db", str(self.db_path), "devices", "import", str(excel_csv)])
        self.assertEqual(code_imp, 0, stderr_imp)
        self.assertIn("2", stdout_imp)

        code_list, stdout_list, stderr_list = _run_admin(["--db", str(self.db_path), "devices", "list"])
        self.assertEqual(code_list, 0, stderr_list)
        self.assertIn("light.hall_ceiling", stdout_list)
        self.assertIn("共享", stdout_list)
        self.assertIn("小芳", stdout_list)
        self.assertNotIn("switch.hidden_setting", stdout_list)

    def test_import_wrong_line_changes_nothing(self) -> None:
        before = self.store.list_devices()
        bad_csv = Path(self.tmp.name) / "bad.csv"
        bad_csv.write_text(
            "entity_id,name,aliases,room,state,allowed,owner\n"
            "light.hall_ceiling,大厅顶灯,,大厅,off,yes,shared\n"
            "lock.front_door,大门锁,,玄关,locked,yes,shared\n"
            "light.north_lamp,北卧灯,,北卧,off,yes,不存在的人\n",
            encoding="utf-8-sig",
        )
        code, stdout, stderr = _run_admin(["--db", str(self.db_path), "devices", "import", str(bad_csv)])
        self.assertEqual(code, 1)
        self.assertIn("第 3 行", stderr)
        self.assertIn("第 4 行", stderr)
        self.assertEqual(self.store.list_devices(), before)


class TestAppIntegration(unittest.TestCase):
    def test_app_without_ha_stays_not_available(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            ps = PeopleStore(data_dir / "butler.db")
            ps.add_person("p_owner", "阿明", "owner", default_room="书房")
            ps.close()
            settings = app.load_app_settings(
                env={
                    "WHATSAPP_HOOK_HMAC_KEY": "test_hmac_key",
                    "BUTLER_DATA_DIR": str(data_dir),
                    "BUTLER_WEBHOOK_PORT": "0",
                },
                env_file=Path("nonexistent.env"),
            )
            rt = app.build_app_runtime(settings)
            try:
                self.assertIsNone(rt.home_device_store)
                rt.server.controller.sandbox.caller = "阿明"
                res_lookup = rt.server.controller.sandbox.execute("home_lookup", {})
                res_ctrl = rt.server.controller.sandbox.execute("home_control", {"targets": []})
                self.assertEqual(res_lookup["status"], "not_available")
                self.assertEqual(res_ctrl["status"], "not_available")
            finally:
                rt.close()

    def test_app_with_ha_registers_and_closes_cleanly(self) -> None:
        ha = _FakeHAServer()
        self.addCleanup(ha.close)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            db_path = data_dir / "butler.db"
            ps, reg, ds = _seed_household(db_path)
            ds.close()
            reg.close()
            ps.close()
            settings = app.load_app_settings(
                env={
                    "WHATSAPP_HOOK_HMAC_KEY": "test_hmac_key",
                    "BUTLER_DATA_DIR": str(data_dir),
                    "BUTLER_WEBHOOK_PORT": "0",
                    "HA_URL": ha.base_url,
                    "HA_TOKEN": _TEST_TOKEN,
                },
                env_file=Path("nonexistent.env"),
            )
            self.assertNotIn(_TEST_TOKEN, repr(settings))
            rt = app.build_app_runtime(settings)
            try:
                self.assertIsNotNone(rt.home_device_store)
                rt.server.controller.sandbox.caller = "阿明"
                res = rt.server.controller.sandbox.execute("home_lookup", {"room": "大厅"})
                self.assertIs(res["ok"], True)
                self.assertTrue(len(res["devices"]) >= 1)
            finally:
                rt.close()


if __name__ == "__main__":
    unittest.main()
