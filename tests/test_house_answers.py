"""Answering the house group: a quote or a reaction, the question about devices, a restart command that hangs."""

from __future__ import annotations

import functools
import io
import json
import logging
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

import tests.test_house_notices as house
from butler import admin
from butler.agent_tools import ButlerTools
from butler.app import ha_restarter
from butler.backend import LiveBackend
from butler.notices import NOTICE_KINDS, NoticeStore
from butler.waha_adapter import create_waha_server
from tests.test_feature1_whatsapp_identity import _BridgeFixture, _FakeController, _FakeWahaHttpServer, _post_webhook

_GROUP = house._GROUP
_MUM = "60120002222@c.us"
_DEVICES = [{"entity_id": "light.living", "name": "客厅灯"}, {"entity_id": "climate.living", "name": "客厅冷气"}]


class HouseCase(unittest.TestCase):
    _service_ = house.TestHouseNotices._service_
    _restart_service = house.TestHouseNotices._restart_service
    _minutes = house.TestHouseNotices._minutes
    _service = house.TestHouseNotices._service
    _set = house.TestHouseNotices._set
    _washing = house.TestHouseNotices._washing
    _away = house.TestHouseNotices._away
    _go = house.TestHouseNotices._go
    _line = house.TestHouseNotices._line
    _texts = house.TestHouseNotices._texts
    setUp = house.TestHouseNotices.setUp


class TestAnswers(HouseCase):
    def _bridge(self, svc: Any) -> _BridgeFixture:
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.whatsapp, self.butler = _FakeWahaHttpServer(), _FakeController()
        self.addCleanup(self.whatsapp.close)
        with patch("tests.test_feature1_whatsapp_identity.create_waha_server", functools.partial(create_waha_server, notices=svc)):
            bridge = _BridgeFixture(Path(folder.name) / "butler.db", self.whatsapp, self.butler)
        self.addCleanup(bridge.close)
        bridge.people.add_person("p_mum", "陈美", "family")
        bridge.registry.bind_jid(_MUM, "p_mum")
        return bridge

    def _post(self, bridge: _BridgeFixture, event: str, payload: dict[str, Any]) -> None:
        code, _ = _post_webhook(bridge.port, {"event": event, "payload": payload}, hmac_key="test-hmac-secret")
        self.assertEqual(code, 200)
        self.assertTrue(bridge.server.wait_until_idle())

    def _quote(self, bridge: _BridgeFixture, body: str, quoted: str) -> None:
        message = {"id": f"false_{_GROUP}_{body}", "from": _GROUP, "participant": _MUM, "body": body, "replyTo": {"id": quoted}}
        self._post(bridge, "message", message)

    def test_a_quote_stops_the_reminders(self) -> None:
        svc = self._washing()
        self._quote(self._bridge(svc), "收到", "wamid_1")
        self._minutes(svc, 60)
        self.assertEqual(len(self._texts()), 1)
        self.assertEqual(self.butler.calls, [])

    def test_a_reaction_stops_the_reminders_and_taking_one_back_does_not(self) -> None:
        """WAHA answers a send and names a reacted message as true_<chat>_<id>; a quote carries <id> alone."""
        sent_as = f"true_{_GROUP}_3EB0AA_60110000009@c.us"
        for emoji, told in (("👍", 1), ("", 3)):
            with self.subTest(emoji=emoji):
                house.TestHouseNotices.setUp(self)  # type: ignore[arg-type]
                send = self.waha.send_text
                self.waha.send_text = lambda chat, text: {**send(chat, text), "id": sent_as}  # type: ignore[method-assign]
                svc = self._washing()
                reaction = {"text": emoji, "messageId": sent_as}
                self._post(self._bridge(svc), "message.reaction", {"from": _GROUP, "fromMe": False, "reaction": reaction})
                self._minutes(svc, 60)
                self.assertEqual(len(self._texts()), told)
                self.assertEqual(svc.acknowledge(_GROUP, "3EB0AA"), True)

    def test_quoting_the_question_hands_its_devices_to_the_butler(self) -> None:
        svc = self._away()
        for person in ("person.owner", "person.mei", "person.hua"):
            self._go(person, 20)
        self._minutes(svc, 1)
        bridge = self._bridge(svc)
        self._quote(bridge, "要", "wamid_1")
        self.assertEqual([c["goal"] for c in self.butler.calls], ["要"])
        self.assertEqual(self.butler.sandbox.asked_devices, _DEVICES)
        self._quote(bridge, "要吗", "wamid_77")  # not a notice: not for the butler
        self.assertEqual(len(self.butler.calls), 1)


class TestAskedForm(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.backend = LiveBackend()
        self.backend.asked_devices = _DEVICES

        def control(args: dict[str, Any]) -> dict[str, Any]:
            self.calls.append(args)
            return {"ok": True, "controlled": [{"entity_id": t["entity_id"], "outcome": "done"} for t in args["targets"]]}

        self.backend.register("home_control", control, readback=lambda args, result: True)
        self.tools = ButlerTools(self.backend, lambda: house._at(23, 13))

    def test_offered_only_while_the_question_is_quoted(self) -> None:
        self.backend.asked_devices = []
        with patch("butler.agent_tools.home_tool", return_value={"name": "home"}):
            self.assertNotIn("asked", [t["name"] for t in self.tools.available()])
            self.backend.asked_devices = _DEVICES
            self.assertIn("asked", [t["name"] for t in self.tools.available()])

    def test_all_some_or_none(self) -> None:
        result = self.tools.run("asked", {"answer": "全部关掉"}, {})
        self.assertEqual(result, {"ok": True, "已关掉": ["客厅灯", "客厅冷气"]})
        self.tools.run("asked", {"answer": "只关其中几样", "which": ["客厅冷气"]}, {})
        self.assertEqual(self.calls[-1], {"targets": [{"entity_id": "climate.living", "service": "climate.turn_off"}]})
        self.tools.run("asked", {"answer": "都不关"}, {})
        self.assertIn("missing", self.tools.run("asked", {"answer": "只关其中几样"}, {}))
        self.assertEqual(len(self.calls), 2)


class TestRestartCommand(HouseCase):
    def test_a_restart_that_hangs_does_not_hold_up_the_round(self) -> None:
        svc = self._line(alive=False, works=True)
        release = threading.Event()
        self.addCleanup(release.set)
        svc.restart_home_assistant = lambda: release.wait(60)
        self._minutes(svc, 5)
        started = time.monotonic()
        self._minutes(svc, 1)  # the round that runs the command
        self.assertLess(time.monotonic() - started, 10)
        self._minutes(svc, 6)
        self.assertEqual(len(self._texts()), 1)

    def test_the_command_is_run_without_a_shell_and_within_its_time(self) -> None:
        python = Path(sys.executable).as_posix()
        self.assertIsNone(ha_restarter(""))
        self.assertTrue(ha_restarter(f'"{python}" -c "pass"')())
        with self.assertLogs("butler.app", "ERROR"):
            logging.disable(logging.NOTSET)
            self.assertFalse(ha_restarter(f'"{python}" -c "import time; time.sleep(30)"', timeout=0.5)())
            self.assertFalse(ha_restarter("no-such-command-here")())


class TestTextAndOldDatabases(HouseCase):
    def test_the_washing_notice_offers_a_reaction_only_when_reactions_arrive(self) -> None:
        for heard in (False, True):
            with self.subTest(heard=heard):
                house.TestHouseNotices.setUp(self)  # type: ignore[arg-type]
                self.notice_store.reactions_heard = heard
                self._minutes(self._washing(), 11)
                told, asked = self._texts()
                self.assertNotIn("引用", told)
                self.assertEqual("点个赞" in asked, heard)
                self.assertIn("引用", asked)

    def test_a_database_with_rain_rows_still_opens_and_sends_none(self) -> None:
        with self.notice_store._lock, self.notice_store._write_tx() as conn:
            conn.execute("INSERT INTO notice_person_prefs VALUES ('p_owner', 'rain', 1, 0)")
        self.notice_store.set_setting("rain_ahead_hours", 2)
        self.notice_store.enqueue_delivery("rain:1", kind="rain", person_id="p_owner", chat_id="60110000001@c.us", text="要下雨了")
        svc = self._restart_service()
        self.assertEqual((svc.tick(), self.waha.sent), (0, []))
        self.assertNotIn("rain", NOTICE_KINDS)
        self.assertIsNone(self.notice_store.get_setting("rain_ahead_hours"))


class TestAdmin(unittest.TestCase):
    def test_numbers_and_machines(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            db, machines = Path(folder) / "butler.db", Path(folder) / "machines.json"
            machines.write_text(json.dumps([house._WASHER], ensure_ascii=False), encoding="utf-8")

            def run(*args: str) -> tuple[int, str]:
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(out):
                    code = admin.main(["--db", str(db), "notices", *args], env={})
                return code, out.getvalue()

            for args in (["battery", "9", "20"], ["battery", "all"], ["away", "5"], ["ha-down", "5"],
                         ["appliances", str(machines)], ["reactions", "on"]):
                self.assertEqual(run(*args)[0], 0, args)
            for args in (["battery", "20", "9"], ["away", "-1"], ["ha-down", "soon"], ["appliances", "no-such-file"]):
                self.assertEqual(run(*args)[0], 1, args)
            shown = run("list")[1]
            for part in ("所有带电池的传感器", "9%", "20%", "5 公里", "5 分钟", "开", "sensor.washer_phase"):
                self.assertIn(part, shown)

    def test_group_and_switches(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            db = Path(folder) / "butler.db"
            out = io.StringIO()
            with redirect_stdout(out):
                for args in (["group", _GROUP], ["on", "low_battery"], ["on", "ha_unreachable"], ["off", "ha_unreachable"], ["list"]):
                    self.assertEqual(admin.main(["--db", str(db), "notices", *args], env={}), 0)
            store = NoticeStore(db)
            try:
                self.assertEqual((store.house_group, store.house_enabled("low_battery"), store.house_enabled("ha_unreachable")), (_GROUP, True, False))
            finally:
                store.close()
            self.assertIn(_GROUP, out.getvalue())


if __name__ == "__main__":
    unittest.main()
