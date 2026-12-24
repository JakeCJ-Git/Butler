"""Weather service and tool tests against Home Assistant's weather.get_forecasts?return_response."""

from __future__ import annotations

import copy
import json
import re
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from butler.agent_tools import INTENTS, ButlerTools
from butler.app import AppSettings, build_app_runtime
from butler.backend import LiveBackend
from butler.ha_client import HAClient
from butler.identity import PeopleStore, PersonRegistry
from butler.permissions import PermissionStore
from butler.time_reader import TimeReader, on_the_calendar
from butler.weather import WeatherService, register_weather_tool

TZ_KL = ZoneInfo("Asia/Kuala_Lumpur")
_LATIN_RE = re.compile(r"[A-Za-z]")
_TEST_TOKEN = "FAKE_WEATHER_TOKEN_123"


def _sample_weather_data() -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Invented met.no weather entity and forecasts in UTC."""
    state = {
        "entity_id": "weather.forecast_home",
        "state": "partlycloudy",
        "attributes": {
            "temperature": 31.0,
            "temperature_unit": "°C",
            "humidity": 68,
            "wind_speed": 10.5,
            "supported_features": 3,
            "friendly_name": "Forecast Home",
        },
    }
    # 2026-12-22 11:30+08:00 == 2026-12-22 03:30+00:00
    hourly = [
        # 10:00 KL (02:00 UTC) - past, had rain earlier, should be excluded for "now and rest of today"
        {"datetime": "2026-12-22T02:00:00+00:00", "condition": "rainy", "temperature": 27.0, "precipitation": 3.0, "precipitation_probability": 90},
        # 12:00 KL (04:00 UTC) - sunny
        {"datetime": "2026-12-22T04:00:00+00:00", "condition": "sunny", "temperature": 33.0, "precipitation": 0.0, "precipitation_probability": 0},
        # 15:00 KL (07:00 UTC) - afternoon rain
        {"datetime": "2026-12-22T07:00:00+00:00", "condition": "lightning-rainy", "temperature": 29.0, "precipitation": 4.2, "precipitation_probability": 80},
        # 20:00 KL (12:00 UTC) - tonight clear
        {"datetime": "2026-12-22T12:00:00+00:00", "condition": "clear-night", "temperature": 25.0, "precipitation": 0.0, "precipitation_probability": 0},
        # 2026-12-23 00:00 KL == 2026-12-22 16:00 UTC (tests UTC->KL date boundary)
        {"datetime": "2026-12-22T16:00:00+00:00", "condition": "clear-night", "temperature": 24.0, "precipitation": 0.0, "precipitation_probability": 0},
        # 2026-12-23 09:00 KL == 01:00 UTC - tomorrow morning dry
        {"datetime": "2026-12-23T01:00:00+00:00", "condition": "sunny", "temperature": 28.0, "precipitation": 0.0, "precipitation_probability": 0},
        # 2026-12-23 15:00 KL == 07:00 UTC - tomorrow afternoon rain
        {"datetime": "2026-12-23T07:00:00+00:00", "condition": "rainy", "temperature": 30.0, "precipitation": 5.5, "precipitation_probability": 75},
    ]
    daily = [
        {"datetime": "2026-12-22T04:00:00+00:00", "condition": "lightning-rainy", "temperature": 33.0, "templow": 25.0, "precipitation": 4.2, "precipitation_probability": 80},
        {"datetime": "2026-12-23T04:00:00+00:00", "condition": "rainy", "temperature": 30.0, "templow": 24.0, "precipitation": 5.5, "precipitation_probability": 75},
        {"datetime": "2026-12-24T04:00:00+00:00", "condition": "cloudy", "temperature": 29.0, "templow": 24.0, "precipitation": 0.0, "precipitation_probability": 0},
        {"datetime": "2026-12-25T04:00:00+00:00", "condition": "sunny", "temperature": 34.0, "templow": 25.0, "precipitation": 0.0, "precipitation_probability": 0},
        {"datetime": "2026-12-26T04:00:00+00:00", "condition": "sunny", "temperature": 35.0, "templow": 25.0, "precipitation": 0.0, "precipitation_probability": 0},
        {"datetime": "2026-12-27T04:00:00+00:00", "condition": "partlycloudy", "temperature": 33.0, "templow": 25.0, "precipitation": 0.0, "precipitation_probability": 0},
    ]
    return state, hourly, daily


class _FakeHAWeatherServer:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.state, self.hourly, self.daily = _sample_weather_data()
        self.include_weather = True
        self.fail_status: int | None = None
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.headers.get("Authorization") != f"Bearer {_TEST_TOKEN}":
                    self._send_json(401, {"message": "Unauthorized"})
                    return
                with server_ref.lock:
                    server_ref.calls.append(("GET", self.path, None))
                    if server_ref.fail_status:
                        self._send_json(server_ref.fail_status, {"message": "error"})
                        return
                    if self.path == "/api/states":
                        states = [copy.deepcopy(server_ref.state)] if server_ref.include_weather else []
                        self._send_json(200, states)
                        return
                    if self.path == f"/api/states/{urllib.parse.quote(server_ref.state['entity_id'], safe='')}" and server_ref.include_weather:
                        self._send_json(200, copy.deepcopy(server_ref.state))
                        return
                self._send_json(404, {"message": "Not found"})

            def do_POST(self) -> None:  # noqa: N802
                if self.headers.get("Authorization") != f"Bearer {_TEST_TOKEN}":
                    self._send_json(401, {"message": "Unauthorized"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                with server_ref.lock:
                    server_ref.calls.append(("POST", self.path, body))
                    if server_ref.fail_status:
                        self._send_json(server_ref.fail_status, {"message": "error"})
                        return
                    if self.path == "/api/services/weather/get_forecasts?return_response":
                        eid = str(body.get("entity_id") or "")
                        ftype = str(body.get("type") or "")
                        if eid != server_ref.state["entity_id"] or not server_ref.include_weather:
                            self._send_json(200, {"changed_states": [], "service_response": {}})
                            return
                        rows = server_ref.hourly if ftype == "hourly" else server_ref.daily if ftype == "daily" else []
                        self._send_json(200, {"changed_states": [], "service_response": {eid: {"forecast": copy.deepcopy(rows)}}})
                        return
                self._send_json(400, {"message": "Bad request"})

            def _send_json(self, code: int, payload: Any) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self) -> None:
        self.srv.shutdown()
        self.thread.join(timeout=5.0)
        self.srv.server_close()


class TestWeather(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.folder.cleanup)
        self.db = Path(self.folder.name) / "butler.db"
        self.ha = _FakeHAWeatherServer()
        self.addCleanup(self.ha.close)
        self.people = PeopleStore(self.db)
        self.people.add_person("p_ming", "阿明", "owner")
        self.people.add_person("p_mei", "阿美", "family")
        self.people.add_person("p_guard", "老王", "security")
        self.registry = PersonRegistry(people_store=self.people, sqlite_path=self.db)
        self.permissions = PermissionStore(self.db)
        self.backend = LiveBackend(
            caller="阿明", chat_id="1@c.us", person_registry=self.registry, permission_store=self.permissions
        )
        self.now = datetime(2026, 12, 22, 11, 30, tzinfo=TZ_KL)
        self.client = HAClient(self.ha.base_url, _TEST_TOKEN, timeout=2.0)
        self.service = WeatherService(ha_client=self.client, now_fn=lambda: self.now)
        register_weather_tool(self.backend, self.service)
        self.forms: dict[str, dict[str, Any]] = {}
        self.tools = ButlerTools(
            self.backend,
            lambda: self.now,
            TimeReader(lambda messages, form: self.forms.get(messages[-1]["content"], {})),
        )
        for store in (self.people, self.registry, self.permissions):
            self.addCleanup(store.close)

    def ask(self, message: str, when: str = "", form: dict[str, Any] | None = None) -> dict[str, Any]:
        self.backend.current_goal = message
        if form is not None:
            self.forms[message] = form
            if when:
                self.forms[when] = form
        return self.tools.run("weather", {"when": when} if when else {}, {})

    def test_tool_is_offered_and_uses_return_response(self) -> None:
        names = [t["name"] for t in self.tools.available()]
        self.assertIn("weather", names)
        self.assertIn("weather", INTENTS)
        plain = ButlerTools(LiveBackend(caller="阿明"), lambda: self.now)
        self.assertNotIn("weather", [t["name"] for t in plain.available()])

        res = self.ask("要带伞吗")
        self.assertTrue(res["ok"], res)
        post_paths = [path for method, path, _ in self.ha.calls if method == "POST"]
        self.assertEqual(post_paths, ["/api/services/weather/get_forecasts?return_response"])

    def test_nothing_said_gives_now_and_rest_of_today_excluding_past(self) -> None:
        res = self.ask("要带伞吗")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["now"], "多云，31°C")
        self.assertIn("雷阵雨", res["weather"])
        self.assertIn("25到33°C", res["weather"])
        self.assertIn("80%", res["weather"])
        self.assertIn("4.2毫米", res["weather"])
        # Past 10:00 KL slot (27C, 90%) must not appear
        self.assertNotIn("90%", res["weather"])

    def test_part_of_day_filters_utc_to_kl_and_omits_zero_rain(self) -> None:
        # Tonight (18:00-24:00 KL) is clear-night, 25°C, 0 rain
        res = self.ask("今晚冷吗", "今晚", {"哪天": "今天", "时段": "晚上"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["weather"], "晴，25°C")
        self.assertNotIn("雨", res["weather"])

        # Tomorrow morning (06:00-12:00 KL): dry sunny 28°C, NOT tomorrow afternoon's rain
        res = self.ask("明早天气", "明早", {"哪天": "明天", "时段": "早上"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["weather"], "晴，28°C")
        self.assertNotIn("雨", res["weather"])

        # Tomorrow afternoon (12:00-19:00 KL): rainy 30°C, 75%, 5.5mm
        res = self.ask("明天下午", "明天下午", {"哪天": "明天", "时段": "下午"})
        self.assertTrue(res["ok"], res)
        self.assertIn("有雨", res["weather"])
        self.assertIn("75%", res["weather"])
        self.assertIn("5.5毫米", res["weather"])

    def test_whole_day_and_weekend_use_daily_forecast(self) -> None:
        res = self.ask("明天天气", "明天", {"哪天": "明天"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["weather"], "有雨，24到30°C，降雨概率75%，雨量约5.5毫米")

        res = self.ask("周末热不热", "周末", {"哪天": "这个周末"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["days"]), 2)
        self.assertIn("12月26日（周六）：晴，25到35°C", res["days"])
        self.assertIn("12月27日（周日）：多云，25到33°C", res["days"])

    def test_beyond_forecast_partial_and_past_are_honest(self) -> None:
        # Beyond Dec 27 -> error mentioning Dec 27, no Latin letters so LiveBackend keeps it
        res = self.ask("下个月一号", "下个月1号", {"哪天": "下个月1号"})
        self.assertFalse(res["ok"])
        self.assertIn("12月27日", res["error"])
        self.assertIsNone(_LATIN_RE.search(res["error"]))

        # Partial range: Dec 26..Dec 30 (only Dec 26-27 covered)
        res = self.ask("26号到30号", "26号到30号", {"哪天": "26号", "到哪天": "30号"})
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["days"]), 2)
        self.assertIn("只到12月27日", res["note"])

        # Past time of day (asked at 21:00 about morning)
        self.now = datetime(2026, 12, 22, 21, 0, tzinfo=TZ_KL)
        res = self.ask("今天早上", "今天早上", {"哪天": "今天", "时段": "早上"})
        self.assertFalse(res["ok"])
        self.assertIn("过去", res["error"])
        self.assertIsNone(_LATIN_RE.search(res["error"]))

    def test_ha_errors_empty_forecast_and_permissions(self) -> None:
        with self.ha.lock:
            self.ha.hourly = []
            self.ha.daily = []
        res = self.ask("明天", "明天", {"哪天": "明天"})
        self.assertFalse(res["ok"])
        self.assertIn("没有数据", res["error"])
        self.assertIsNone(_LATIN_RE.search(res["error"]))

        with self.ha.lock:
            self.ha.state["state"] = "unavailable"
        res = self.ask("要带伞吗")
        self.assertFalse(res["ok"])
        self.assertIn("不可用", res["error"])

        with self.ha.lock:
            self.ha.state["state"] = "partlycloudy"
            self.ha.fail_status = 500
        res = self.ask("明天", "明天", {"哪天": "明天"})
        self.assertFalse(res["ok"])
        self.assertIn("连不上", res["error"])

        # Family allowed, security denied without calling HA
        with self.ha.lock:
            self.ha.fail_status = None
            self.ha.calls.clear()
        self.backend.caller = "阿美"
        self.assertTrue(self.backend.execute("weather_ask", {})["ok"])
        self.ha.calls.clear()
        self.backend.caller = "老王"
        denied = self.backend.execute("weather_ask", {})
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["status"], "no_permission")
        self.assertEqual(self.ha.calls, [])

    def test_app_registers_weather_when_ha_is_configured(self) -> None:
        app_db = Path(self.folder.name) / "app.db"
        ps = PeopleStore(app_db)
        ps.add_person("u1", "主人", "owner")
        ps.close()
        env_file = Path(self.folder.name) / ".env"
        env_file.write_text("", encoding="utf-8")
        settings = AppSettings(
            waha_base_url="http://127.0.0.1:9",
            waha_api_key="k",
            waha_session="default",
            webhook_hmac_key="hmac",
            webhook_host="127.0.0.1",
            webhook_port=0,
            data_dir=Path(self.folder.name),
            db_path=app_db,
            bot_mention="@管家",
            ollama_base_url="http://127.0.0.1:9",
            ollama_model="butler-text:4b",
            whisper_model="small",
            ha_url=self.ha.base_url,
            ha_token=_TEST_TOKEN,
        )
        runtime = build_app_runtime(settings, stt=object())
        self.addCleanup(runtime.close)
        sandbox = runtime.server.controller.sandbox
        sandbox.caller = "主人"
        self.assertIn("weather_ask", sandbox.available_tools())
        res = sandbox.execute("weather_ask", {})
        self.assertTrue(res["ok"], res)

    def test_time_reader_parts_of_day_for_weather(self) -> None:
        now = datetime(2026, 12, 22, 11, 30)
        afternoon = on_the_calendar({"时段": "下午"}, now)
        self.assertEqual((afternoon.start, afternoon.end, afternoon.whole_days), (datetime(2026, 12, 22, 12, 0), datetime(2026, 12, 22, 19, 0), False))
        weekend = on_the_calendar({"哪天": "这个周末", "时段": "晚上"}, now)
        self.assertEqual((weekend.start, weekend.end, weekend.whole_days), (datetime(2026, 12, 26, 0, 0), datetime(2026, 12, 27, 0, 0), True))


if __name__ == "__main__":
    unittest.main()
