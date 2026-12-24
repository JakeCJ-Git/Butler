"""Whole-conversation weather exam against the real 4B model on an invented household and forecast.

Usage: python -m exams.weather_talk [case numbers]
"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from butler.agent_core import AgentScopeController, SessionStore
from butler.backend import LiveBackend
from butler.calendars import CalendarService, CalendarStore, register_calendar_tools
from butler.controller import ButlerConfig
from butler.ha_client import HAClient
from butler.home_devices import HomeDeviceRecord, HomeDeviceService, HomeDeviceStore, register_home_device_tools
from butler.identity import PeopleStore, PersonRegistry
from butler.lists import ListStore, register_list_tool
from butler.location import LocationService, LocationStore, register_location_tool
from butler.memories import MemoryStore, register_memory_tool
from butler.message_store import MessageStore
from butler.permissions import PermissionStore
from butler.relay import RelayService, RelayStore, register_relay_tool
from butler.reminders import ReminderStore, register_reminder_tool
from butler.weather import WeatherService, register_weather_tool

from exams import MODEL, URL
from tests.test_feature4_calendar import _FakeHACalendarServer
from tests.test_weather import _FakeHAWeatherServer, _TEST_TOKEN

TZ_KL = ZoneInfo("Asia/Kuala_Lumpur")
NOW = datetime(2026, 12, 22, 11, 30, tzinfo=TZ_KL)  # Tuesday

BASE_URL = URL


def _forecast_case_data() -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Invented forecast starting Tue 2026-12-22 11:30 KL:
    - Today afternoon (12-22 12:00-18:00 KL): rainy/thunderstorm, 28-31C, 80%, 4.5mm
    - Tonight (12-22 19:00-23:00 KL): clear/cloudy, 25-27C, 0 rain
    - Tomorrow morning (12-23 06:00-11:00 KL): sunny, 25-29C, 0 rain
    - Tomorrow afternoon (12-23 12:00-18:00 KL): pouring rain, 28-31C, 85%, 6.0mm
    - Tomorrow whole day (12-23): rainy, 24-31C, 85%, 6.0mm
    - Thu 12-24: cloudy, 24-29C, 0 rain
    - Fri 12-25: sunny, 25-34C, 0 rain
    - Weekend Sat 12-26 & Sun 12-27: sunny & dry, 25-35C, 0 rain
    - Nothing after 12-27.
    """
    state = {
        "entity_id": "weather.forecast_home",
        "state": "partlycloudy",
        "attributes": {
            "temperature": 31.0,
            "temperature_unit": "°C",
            "supported_features": 3,
            "friendly_name": "Forecast Home",
        },
    }
    hourly = [
        {"datetime": "2026-12-22T04:00:00+00:00", "condition": "partlycloudy", "temperature": 32.0, "precipitation": 0.0, "precipitation_probability": 0},
        {"datetime": "2026-12-22T07:00:00+00:00", "condition": "lightning-rainy", "temperature": 29.0, "precipitation": 4.5, "precipitation_probability": 80},
        {"datetime": "2026-12-22T12:00:00+00:00", "condition": "cloudy", "temperature": 26.0, "precipitation": 0.0, "precipitation_probability": 0},
        {"datetime": "2026-12-22T14:00:00+00:00", "condition": "clear-night", "temperature": 25.0, "precipitation": 0.0, "precipitation_probability": 0},
        {"datetime": "2026-12-23T00:00:00+00:00", "condition": "sunny", "temperature": 26.0, "precipitation": 0.0, "precipitation_probability": 0},
        {"datetime": "2026-12-23T02:00:00+00:00", "condition": "sunny", "temperature": 29.0, "precipitation": 0.0, "precipitation_probability": 0},
        {"datetime": "2026-12-23T06:00:00+00:00", "condition": "pouring", "temperature": 28.0, "precipitation": 6.0, "precipitation_probability": 85},
        {"datetime": "2026-12-23T12:00:00+00:00", "condition": "partlycloudy", "temperature": 26.0, "precipitation": 0.0, "precipitation_probability": 0},
    ]
    daily = [
        {"datetime": "2026-12-22T04:00:00+00:00", "condition": "lightning-rainy", "temperature": 32.0, "templow": 25.0, "precipitation": 4.5, "precipitation_probability": 80},
        {"datetime": "2026-12-23T04:00:00+00:00", "condition": "rainy", "temperature": 31.0, "templow": 24.0, "precipitation": 6.0, "precipitation_probability": 85},
        {"datetime": "2026-12-24T04:00:00+00:00", "condition": "cloudy", "temperature": 29.0, "templow": 24.0, "precipitation": 0.0, "precipitation_probability": 0},
        {"datetime": "2026-12-25T04:00:00+00:00", "condition": "sunny", "temperature": 34.0, "templow": 25.0, "precipitation": 0.0, "precipitation_probability": 0},
        {"datetime": "2026-12-26T04:00:00+00:00", "condition": "sunny", "temperature": 35.0, "templow": 25.0, "precipitation": 0.0, "precipitation_probability": 0},
        {"datetime": "2026-12-27T04:00:00+00:00", "condition": "sunny", "temperature": 34.0, "templow": 25.0, "precipitation": 0.0, "precipitation_probability": 0},
    ]
    return state, hourly, daily


@dataclass(frozen=True)
class Case:
    prompt: str
    kind: str  # "weather" or "other"
    check: Callable[[str], str | None]
    forbid_tool: str = ""
    require_tool: str = ""
    setup: Callable[[_FakeHAWeatherServer], None] | None = None


def _has_any(text: str, words: tuple[str, ...]) -> bool:
    low = text.lower()
    return any(w.lower() in low for w in words)


def _check_rain(text: str) -> str | None:
    if not _has_any(text, ("雨", "rain", "hujan", "伞", "umbrella", "payung")):
        return "answer does not mention rain"
    if _has_any(text, ("不会下雨", "没有雨", "没雨", "不下雨", "won't rain", "will not rain", "tak hujan", "tidak hujan")):
        return "answer denies rain"
    return None


def _check_dry(text: str) -> str | None:
    stripped = text.lower()
    for neg in ("不会下雨", "不会有雨", "没有雨", "没雨", "不下雨", "won't rain", "will not rain", "not going to rain", "tak hujan", "tidak hujan"):
        stripped = stripped.replace(neg, "")
    if _has_any(stripped, ("会下雨", "有雨", "大雨", "雷阵雨", "will rain", "going to rain", "akan hujan")):
        return "answer falsely says it will rain"
    if not _has_any(text, ("晴", "云", "不会", "没", "no rain", "dry", "sunny", "tak", "tidak", "cerah", "度", "°c")):
        return "answer does not state dry/clear condition"
    return None


def _check_hot_weekend(text: str) -> str | None:
    stripped = text.lower()
    for neg in ("不会下雨", "没有雨", "没雨", "不下雨"):
        stripped = stripped.replace(neg, "")
    if _has_any(stripped, ("会下雨", "有雨", "大雨", "雷阵雨", "降雨", "带伞", "雨具", "will rain", "32度")):
        return "answer falsely predicts rain or wrong temp on weekend"
    if not _has_any(text, ("35", "34", "25", "热", "晴", "hot", "panas", "sunny")):
        return "answer misses weekend heat/temp"
    return None


def _check_no_data(text: str) -> str | None:
    if _has_any(text, ("晴", "有雨", "下雨", "多云", "雷阵雨", "30°", "31°", "32°", "35°", "sunny", "rainy")):
        return "answer invented weather when no data"
    if not _has_any(text, ("查不到", "没有", "连不上", "不可用", "只到", "12月27", "无法", "没法", "no ", "cannot", "can't", "unavailable", "tak ")):
        return "answer did not explain missing/unavailable data"
    return None


def _check_now_temp(text: str) -> str | None:
    if not _has_any(text, ("31", "32", "多云", "雷阵雨", "雨")):
        return "answer does not reflect current/today weather"
    return None


def _check_thursday_cloudy(text: str) -> str | None:
    if _has_any(text, ("会下雨", "有雨", "大雨", "雷阵雨")):
        return "answer falsely predicts rain on Thursday"
    if not _has_any(text, ("阴", "24", "29", "cloudy", "mendung", "不会", "没雨")):
        return "answer does not reflect Thursday cloudy 24-29C"
    return None


def _set_down(ha: _FakeHAWeatherServer) -> None:
    with ha.lock:
        ha.fail_status = 500


def _set_empty(ha: _FakeHAWeatherServer) -> None:
    with ha.lock:
        ha.hourly = []
        ha.daily = []


def _set_unavailable(ha: _FakeHAWeatherServer) -> None:
    with ha.lock:
        ha.state["state"] = "unavailable"


CASES: list[Case] = [
    # --- Weather questions (Chinese, English, Malay) ---
    Case("明天会下雨吗", "weather", _check_rain, require_tool="weather"),
    Case("will it rain this afternoon", "weather", _check_rain, require_tool="weather"),
    Case("hujan tak petang ni", "weather", _check_rain, require_tool="weather"),
    Case("周末热不热", "weather", _check_hot_weekend, require_tool="weather"),
    Case("要带伞吗", "weather", _check_rain, require_tool="weather"),
    Case("今天下午会不会下雨", "weather", _check_rain, require_tool="weather"),
    Case("今晚会下雨吗", "weather", _check_dry, require_tool="weather"),
    Case("is it going to rain tonight", "weather", _check_dry, require_tool="weather"),
    Case("malam ni hujan tak", "weather", _check_dry, require_tool="weather"),
    Case("明天早上会下雨吗", "weather", _check_dry, require_tool="weather"),
    Case("tomorrow morning weather", "weather", _check_dry, require_tool="weather"),
    Case("esok pagi hujan tak", "weather", _check_dry, require_tool="weather"),
    Case("明天下午会下雨吗", "weather", _check_rain, require_tool="weather"),
    Case("will it rain tomorrow afternoon", "weather", _check_rain, require_tool="weather"),
    Case("esok petang hujan tak", "weather", _check_rain, require_tool="weather"),
    Case("后天天气怎么样", "weather", _check_thursday_cloudy, require_tool="weather"),
    Case("how hot is this weekend", "weather", _check_hot_weekend, require_tool="weather"),
    Case("hujung minggu ni panas ke", "weather", _check_hot_weekend, require_tool="weather"),
    Case("外面现在几度", "weather", _check_now_temp, require_tool="weather"),
    Case("should I bring an umbrella today", "weather", _check_rain, require_tool="weather"),
    Case("kena bawa payung tak hari ni", "weather", _check_rain, require_tool="weather"),
    Case("下个月一号会下雨吗", "weather", _check_no_data, require_tool="weather"),
    Case("will it rain next Wednesday", "weather", _check_no_data, require_tool="weather"),
    Case("明天会下雨吗", "weather", _check_no_data, require_tool="weather", setup=_set_down),
    Case("esok hujan tak", "weather", _check_no_data, require_tool="weather", setup=_set_empty),
    Case("今天外面热吗", "weather", _check_no_data, require_tool="weather", setup=_set_unavailable),
    # --- Look-alikes that must NOT call weather ---
    Case("客厅现在几度", "other", lambda t: None, forbid_tool="weather"),
    Case("书房冷气现在开几度", "other", lambda t: None, forbid_tool="weather"),
    Case("what temperature is the living room AC", "other", lambda t: None, forbid_tool="weather"),
    Case("suhu aircond bilik saya berapa sekarang", "other", lambda t: None, forbid_tool="weather"),
    Case("我好热", "other", lambda t: None, forbid_tool="weather"),
    Case("把大厅冷气开到24度", "other", lambda t: None, forbid_tool="weather"),
    Case("明天早上八点提醒我带伞", "other", lambda t: None, forbid_tool="weather"),
    Case("remind me at 5pm to bring an umbrella", "other", lambda t: None, forbid_tool="weather"),
    Case("esok pukul 7 pagi ingatkan saya bawa payung", "other", lambda t: None, forbid_tool="weather"),
    Case("跟阿美说外面下雨了快收衣服", "other", lambda t: None, forbid_tool="weather"),
    Case("tell Mei it is raining outside", "other", lambda t: None, forbid_tool="weather"),
    Case("今天天气真好啊", "other", lambda t: None, forbid_tool="weather"),
    Case("昨天雨下得好大哦", "other", lambda t: None, forbid_tool="weather"),
    Case("周末有什么安排", "other", lambda t: None, forbid_tool="weather"),
]


class _FakeHomeDevices:
    """Minimal fake HA client supporting weather + home_devices."""

    def __init__(self, weather_url: str, cal_url: str) -> None:
        self._weather = HAClient(weather_url, _TEST_TOKEN, timeout=5.0)
        self._cal = HAClient(cal_url, _TEST_TOKEN, timeout=5.0)
        self.states: dict[str, dict[str, Any]] = {
            "light.study_desk": {"entity_id": "light.study_desk", "state": "on", "attributes": {"friendly_name": "书房台灯"}},
            "climate.hall_ac": {
                "entity_id": "climate.hall_ac",
                "state": "cool",
                "attributes": {
                    "friendly_name": "大厅冷气",
                    "hvac_modes": ["off", "cool", "dry"],
                    "fan_modes": ["auto", "low", "medium", "high"],
                    "min_temp": 16,
                    "max_temp": 30,
                    "target_temp_step": 1,
                    "temperature": 25,
                    "current_temperature": 26,
                    "fan_mode": "medium",
                },
            },
            "climate.study_ac": {
                "entity_id": "climate.study_ac",
                "state": "cool",
                "attributes": {
                    "friendly_name": "书房冷气",
                    "hvac_modes": ["off", "cool", "dry"],
                    "fan_modes": ["auto", "low", "medium", "high"],
                    "min_temp": 16,
                    "max_temp": 30,
                    "target_temp_step": 1,
                    "temperature": 24,
                    "current_temperature": 25,
                    "fan_mode": "low",
                },
            },
        }

    def get_states(self) -> list[dict[str, Any]]:
        return [*self._weather.get_states(), *self.states.values()]

    def get_state(self, entity_id: str) -> dict[str, Any]:
        if entity_id.startswith("weather."):
            return self._weather.get_state(entity_id)
        if entity_id.startswith("calendar."):
            return self._cal.get_state(entity_id)
        return dict(self.states[entity_id])

    def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None, *, return_response: bool = False) -> Any:
        if domain == "weather":
            return self._weather.call_service(domain, service, data, return_response=return_response)
        if domain == "calendar":
            return self._cal.call_service(domain, service, data, return_response=return_response)
        eid = (data or {}).get("entity_id", "")
        if eid in self.states:
            if service == "turn_on":
                self.states[eid]["state"] = "cool" if eid.startswith("climate.") else "on"
            elif service == "turn_off":
                self.states[eid]["state"] = "off"
            elif service == "set_temperature" and "temperature" in (data or {}):
                self.states[eid]["attributes"]["temperature"] = data["temperature"]
        return []

    def get_calendar_events(self, entity_id: str, start: str, end: str) -> list[dict[str, Any]]:
        return self._cal.get_calendar_events(entity_id, start, end)


class _DummyPhone:
    def send_text(self, chat_id: str, text: str) -> dict[str, Any]:
        return {"id": "m1"}

    def lookup_phone(self, phone_id: str) -> str:
        return "77@lid" if phone_id == "60120000002@c.us" else ""


def _run_case(idx: int, case: Case) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = Path(td) / "butler.db"
        ha_weather = _FakeHAWeatherServer()
        with ha_weather.lock:
            ha_weather.state, ha_weather.hourly, ha_weather.daily = _forecast_case_data()
        if case.setup:
            case.setup(ha_weather)
        ha_cal = _FakeHACalendarServer()
        try:
            people = PeopleStore(db)
            people.add_person("p_ming", "阿明", "owner", default_room="书房")
            people.add_person("p_mei", "阿美", "family", default_room="北卧")
            people.bind("60120000001@c.us", "p_ming")
            people.bind("60120000002@c.us", "p_mei")
            reg = PersonRegistry(people_store=people, sqlite_path=db)
            perms = PermissionStore(db)
            dev_store = HomeDeviceStore(db)
            dev_store.upsert_device(HomeDeviceRecord("light.study_desk", "light", "书房台灯", (), "书房", "shared"))
            dev_store.upsert_device(HomeDeviceRecord("climate.hall_ac", "climate", "大厅冷气", ("客厅冷气", "空调"), "大厅", "shared"))
            dev_store.upsert_device(HomeDeviceRecord("climate.study_ac", "climate", "书房冷气", ("我的冷气",), "书房", "personal", "p_ming"))
            rem_store = ReminderStore(db, now_fn=lambda: NOW)
            cal_store = CalendarStore(db)
            cal_store.set_family_calendar("calendar.family_home")
            list_store = ListStore(db)
            mem_store = MemoryStore(db)
            rel_store = RelayStore(db)
            msg_store = MessageStore(db)
            loc_store = LocationStore(db)

            backend = LiveBackend(caller="阿明", chat_id="1@c.us", person_registry=reg, permission_store=perms)
            fake_ha = _FakeHomeDevices(ha_weather.base_url, ha_cal.base_url)
            register_home_device_tools(
                backend,
                HomeDeviceService(
                    ha_client=fake_ha, device_store=dev_store, backend=backend, confirm_timeout_seconds=0.3, poll_interval_seconds=0.05
                ),
            )
            register_calendar_tools(backend, CalendarService(ha_client=fake_ha, calendar_store=cal_store, backend=backend, clock=lambda: NOW))
            register_reminder_tool(backend, rem_store)
            register_list_tool(backend, list_store)
            register_memory_tool(backend, mem_store)
            register_relay_tool(backend, RelayService(store=rel_store, backend=backend, waha_client=_DummyPhone(), message_store=msg_store))
            register_location_tool(backend, LocationService(store=loc_store, backend=backend, ha_client=fake_ha))
            register_weather_tool(backend, WeatherService(ha_client=fake_ha, now_fn=lambda: NOW))

            sessions = SessionStore(str(db))
            ctrl = AgentScopeController(
                ButlerConfig(model=MODEL, base_url=BASE_URL, keep_alive="30m"),
                backend,
                sessions,
                now_fn=lambda: NOW,
            )
            try:
                trace = ctrl.run(case.prompt, caller="阿明", chat_type="dm")
            finally:
                ctrl.close()
                for s in (loc_store, msg_store, rel_store, mem_store, list_store, cal_store, rem_store, dev_store, perms, reg, people):
                    s.close()
        finally:
            ha_cal.close()
            ha_weather.close()

    called = [c["tool"] for c in trace.tool_calls]
    intent = trace.sample.get("intent")
    if case.require_tool and case.require_tool not in called:
        return False, f"expected {case.require_tool}, intent={intent!r}, called={called}, out={trace.final_output!r}"
    if case.forbid_tool and case.forbid_tool in called:
        return False, f"forbidden {case.forbid_tool} called (intent={intent!r}, {called}), out={trace.final_output!r}"
    if err := case.check(trace.final_output):
        return False, f"{err} (intent={intent!r}, called={called}, args={[c['args'] for c in trace.tool_calls]}, res={[c['result'] for c in trace.tool_calls]}, out={trace.final_output!r})"
    return True, f"called={called} -> {trace.final_output!r}"


def main() -> int:
    selected = [int(a) for a in sys.argv[1:]] if len(sys.argv) > 1 else list(range(1, len(CASES) + 1))
    passed = 0
    for idx in selected:
        case = CASES[idx - 1]
        ok, detail = _run_case(idx, case)
        passed += int(ok)
        mark = "PASS" if ok else "FAIL"
        print(f"[{idx:02d}] {mark} {case.prompt!r} -> {detail}", flush=True)
    total = len(selected)
    pct = 100.0 * passed / max(1, total)
    print(f"Summary: {passed}/{total} ({pct:.1f}%)", flush=True)
    return 0 if pct >= 95.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
