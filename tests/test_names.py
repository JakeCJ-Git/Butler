"""Own words for things: nicknames, the own room, and a room lent for a while."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from butler.agent_home import home_tool, own_words, plan_home, reachable_devices, spaced
from butler.identity import PeopleStore
from butler.notices import NoticeService, NoticeStore
from butler.own_names import lent_until, names_tool, run_names
from butler.own_settings import allow_tool

from .test_agent_home import NOW, _HomeFixture


class _Phone:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_text(self, chat_id: str, text: str) -> dict[str, str]:
        self.sent.append((chat_id, text))
        return {"id": str(len(self.sent))}


class NicknameTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.fx = _HomeFixture(self.tmp.name)
        self.fx.backend.people_store = self.fx.people

    def tearDown(self) -> None:
        self.fx.close()
        self.tmp.cleanup()

    def _name(self, caller: str, **args: str) -> dict:
        self.fx.backend.caller = caller
        return run_names(self.fx.backend, lambda messages, form: {}, {"who": "对方自己", **args})

    def test_form_and_context_are_unchanged_without_a_nickname(self) -> None:
        self.fx.backend.caller = "阿明"
        before = home_tool(self.fx.backend)
        self.fx.store.set_nickname("p_fam", "小彩虹", "light.hall_strip")  # somebody else's word
        self.assertEqual(before, home_tool(self.fx.backend))

    def test_own_word_stands_beside_the_name_for_its_owner_alone(self) -> None:
        self.assertTrue(self._name("阿明", what="给一个设备起我自己的叫法", name="小彩虹", device="大厅灯带")["ok"])
        self.assertIn("小彩虹就是大厅灯带", home_tool(self.fx.backend)["context"])
        self.assertEqual("开 小彩虹", spaced(self.fx.backend, "开小彩虹"))
        devices = reachable_devices(self.fx.backend)
        meant = own_words(devices, {"room": "没说", "device": "小彩虹", "action": "on"}, "开小彩虹")
        self.assertEqual(("大厅", "大厅灯带"), (meant["room"], meant["device"]))
        planned = plan_home(self.fx.backend, {"room": "没说", "device": "小彩虹", "action": "on"})
        self.assertEqual(["light.hall_strip"], [t["entity_id"] for t in planned["targets"]])
        self.fx.backend.caller = "小芳"
        self.assertNotIn("小彩虹", str(reachable_devices(self.fx.backend)))

    def test_a_taken_name_and_a_device_of_somebody_else_are_refused(self) -> None:
        self.assertFalse(self._name("阿明", what="给一个设备起我自己的叫法", name="北卧空调", device="大厅灯带")["ok"])
        self.assertFalse(self._name("小芳", what="给一个设备起我自己的叫法", name="小亮", device="书房台灯")["ok"])
        self.assertEqual({}, self.fx.store.nicknames("p_fam"))

    def test_moving_in_gives_nothing_new(self) -> None:
        self.assertFalse(self._name("小芳", what="哪个人住哪一间房", name="书房")["ok"])
        self.assertTrue(self._name("小芳", what="哪个人住哪一间房", name="楼上客卧")["ok"])
        self.assertEqual("楼上客卧", self.fx.people.get_person("p_fam").default_room)

    def test_security_is_refused(self) -> None:
        self.fx.people.add_person("p_guard", "阿强", "security")
        self.assertFalse(self._name("阿强", what="改管家对一个人的称呼", name="老板")["ok"])
        self.assertEqual("", self.fx.people.get_person("p_guard").address)


class LentRoomTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "butler.db"
        self.clock = NOW
        self.people = self._open()
        self.people.add_person("p_owner", "阿明", "owner", "书房")
        self.people.add_person("p_fam", "小芳", "family", "北卧")
        self.end = NOW + timedelta(hours=2)
        self.people.lend_room("p_fam", "p_owner", self.end.isoformat())

    def tearDown(self) -> None:
        self.people.close()
        self.tmp.cleanup()

    def _open(self) -> PeopleStore:
        people = PeopleStore(self.db)
        people.now_fn = lambda: self.clock
        return people

    def test_ends_at_the_minute_also_after_a_restart(self) -> None:
        self.clock = self.end - timedelta(seconds=1)
        self.assertEqual(("p_owner",), self.people.get_person("p_fam").room_access)
        self.people.close()
        self.clock = self.end
        self.people = self._open()
        self.assertEqual({}, self.people.room_access_until("p_fam"))
        self.assertEqual((), self.people.list_people()[1].room_access)

    def test_owner_hears_once(self) -> None:
        phone = _Phone()
        self.people.bind("60120000001@c.us", "p_owner")
        self.clock = self.end + timedelta(days=1)  # the butler was off at the minute
        for _ in range(2):  # a restart in between
            store = NoticeStore(self.db, now_fn=lambda: self.clock)
            NoticeService(store=store, people_store=self.people, waha_client=phone).tick()
            store.close()
        self.assertEqual(1, len(phone.sent), phone.sent)
        self.assertIn("小芳", phone.sent[0][1])

    def test_old_database_without_the_column(self) -> None:
        self.people.close()
        conn = sqlite3.connect(self.db)
        conn.executescript(
            "DROP TABLE person_room_access;"
            "CREATE TABLE person_room_access (person_id TEXT NOT NULL, owner_person_id TEXT NOT NULL, PRIMARY KEY (person_id, owner_person_id));"
            "INSERT INTO person_room_access VALUES ('p_fam', 'p_owner');"
        )
        conn.close()
        self.people = self._open()
        self.assertEqual({"p_owner": None}, self.people.room_access_until("p_fam"))

    def test_time_from_the_filled_form(self) -> None:
        read = lambda form: lent_until(type("T", (), {"_form": lambda self, kind, said: form})(), "", NOW)
        self.assertEqual(NOW + timedelta(hours=2), read({"做多久": {"小时": 2}}))
        self.assertEqual(NOW.replace(hour=18), read({"到几点": "下午6:00"}))
        self.assertEqual(NOW.replace(hour=18), read({"到几点": "下午6:00", "做多久": {"小时": 1}}))
        self.assertIsNone(read({"从哪天": "今天"}))
        self.assertIsNone(read({}))


if __name__ == "__main__":
    unittest.main()
