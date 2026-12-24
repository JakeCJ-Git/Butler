"""Where the family is: only what Home Assistant says, only about people who agreed."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from butler.agent_tools import ButlerTools
from butler.backend import LiveBackend
from butler.ha_client import HAConnectionError
from butler.identity import PeopleStore, PersonRegistry
from butler.location import LocationService, LocationStore, register_location_tool
from butler.permissions import PermissionStore
from butler.relay import RelayService, RelayStore, register_relay_tool


class _HomeAssistant:
    def __init__(self) -> None:
        self.places = {"person.mei": "home", "person.hua": "not_home", "person.ming": "home"}
        self.at: dict[str, float] = {}
        self.address: dict = {"state": "unknown"}
        self.asked: list[str] = []
        self.down = False

    def get_state(self, entity_id: str) -> dict:
        self.asked.append(entity_id)
        if self.down:
            raise HAConnectionError("down")
        if entity_id == "zone.home":
            return {"state": "1", "attributes": {"latitude": 3.0, "longitude": 101.0}}
        if entity_id.startswith("sensor."):
            return self.address
        return {"state": self.places[entity_id], "attributes": self.at, "last_updated": "2026-12-22T04:05:00+00:00"}


class TestLocation(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime.fromisoformat("2026-12-22T12:08:00+08:00")
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        db = Path(folder.name) / "butler.db"
        people = PeopleStore(db)
        for pid, name, role in (("p_ming", "阿明", "family"), ("p_mei", "阿美", "family"), ("p_hua", "阿华", "family"), ("p_guard", "老王", "security")):
            people.add_person(pid, name, role)
        self.people = people
        registry, permissions = PersonRegistry(people_store=people, sqlite_path=db), PermissionStore(db)
        self.backend = LiveBackend(caller="阿明", chat_id="1@lid", person_registry=registry, permission_store=permissions)
        self.places, self.ha, relays = LocationStore(db), _HomeAssistant(), RelayStore(db)
        relays.family_group = "9@g.us"
        register_relay_tool(self.backend, RelayService(store=relays, backend=self.backend, waha_client=None, message_store=None))
        register_location_tool(self.backend, LocationService(store=self.places, backend=self.backend, ha_client=self.ha, now_fn=lambda: self.now))
        self.places.set("p_mei", "person.mei", True)
        self.places.set("p_hua", "person.hua", False)
        self.tools = ButlerTools(self.backend, datetime.now)
        for store in (people, registry, permissions, self.places, relays):
            self.addCleanup(store.close)

    def look(self, *who: str) -> list[list[str]]:
        return self.tools.run("where", {"who": list(who)}, {})["card"]

    def test_it_says_what_home_assistant_says(self) -> None:
        for place, said in (("home", "在家"), ("not_home", "在外面"), ("公司", "在「公司」这一带")):
            self.ha.places["person.mei"] = place
            self.assertEqual(self.look("阿美"), [[f"📍 阿美：{said}"]])

    def test_the_part_of_town_how_far_and_the_map(self) -> None:
        self.ha.places["person.mei"] = "not_home"
        self.ha.at = {"latitude": 3.03, "longitude": 101.0, "source": "device_tracker.mei"}
        self.ha.address = {"state": "1, Jalan Satu", "attributes": {"location": [3.03, 101.0], "sub_locality": "Kampung Dua", "locality": "Bandar Tiga"}}
        link = "🗺️ https://www.google.com/maps/search/?api=1&query=3.03%2C101.0"
        self.assertEqual(self.look("阿美"), [["📍 阿美：Kampung Dua，离家 3.3 公里", link]])
        self.assertIn("sensor.mei_geocoded_location", self.ha.asked)
        self.ha.address["attributes"]["sub_locality"] = "null"  # one of the phones writes this for a part it does not know
        self.assertEqual(self.look("阿美"), [["📍 阿美：Bandar Tiga，离家 3.3 公里", link]])
        gone_on = {"location": [3.0735, 101.0], "sub_locality": "Kampung Dua"}  # nearly five kilometres since it looked
        for nothing in ({"state": "unknown"}, {"attributes": {}}, {"attributes": {"location": None, "locality": "x"}}, {"attributes": gone_on}):
            self.ha.address = nothing
            self.assertEqual(self.look("阿美"), [["📍 阿美：在外面，离家 3.3 公里", link]])
        self.ha.places["person.mei"] = "home"
        self.assertEqual(self.look("阿美"), [["📍 阿美：在家"]])

    def test_in_a_group_the_address_is_only_for_the_family(self) -> None:
        self.ha.places["person.mei"] = "not_home"
        self.ha.at = {"latitude": 3.03, "longitude": 101.0}
        self.backend.chat_type, self.backend.chat_id = "group", "8@g.us"
        self.assertEqual(self.look("阿美"), [["📍 阿美：在外面，离家 3.3 公里"], ["地区和地图请私聊问我"]])
        self.assertEqual(self.look("对方自己"), [["📍 您没有开放位置，不知道在不在家"]])
        self.backend.chat_id = "9@g.us"
        self.assertEqual(len(self.look("阿美")[0]), 2)

    def test_where_a_silent_phone_was_is_not_told_as_now(self) -> None:
        for hours, silent in ((1, "1 小时"), (20, "20 小时"), (118, "4 天")):
            self.now = datetime.fromisoformat("2026-12-22T12:08:00+08:00") + timedelta(hours=hours)
            self.assertEqual(self.look("阿美"), [[f"📍 阿美：现在在哪里不知道，手机 {silent}没报位置。最后一次：在家"]])

    def test_who_has_not_agreed_is_not_even_looked_up(self) -> None:
        self.assertEqual(self.look("阿华"), [["📍 阿华没有开放位置，不知道在不在家"]])
        self.assertEqual(self.ha.asked, [])

    def test_everyone_at_once_by_title_and_without_the_group(self) -> None:
        self.people.update_person("p_mei", address="夫人")
        hua = ["📍 阿华没有开放位置，不知道在不在家"]
        self.assertEqual(self.look("全家"), [["📍 在家：夫人"], hua])
        self.places.set("p_ming", "person.ming", False)  # oneself, among oneself
        self.assertEqual(self.look("全家"), [["📍 在家：夫人、您"], hua])
        form = next(t for t in self.tools.available() if t["name"] == "where")
        self.assertEqual(form["input_schema"]["properties"]["who"]["items"]["enum"], ["阿美", "阿华", "对方自己", "全家"])

    def test_nothing_is_guessed_when_home_assistant_is_silent(self) -> None:
        self.ha.places["person.mei"] = "unavailable"
        silent = [["📍 阿美现在查不到位置，不知道在不在家"]]
        self.assertEqual(self.look("阿美"), silent)
        self.ha.down = True
        self.assertEqual(self.look("阿美"), silent)

    def test_guards_may_not_ask(self) -> None:
        self.backend.caller = "老王"
        self.assertFalse(self.backend.execute("location_ask", {"person_ids": ["p_mei"]})["ok"])
        self.assertEqual(self.ha.asked, [])

    def test_no_name_is_a_question_back(self) -> None:
        self.assertEqual(self.tools.run("where", {"who": ["隔壁老李"]}, {}), {"ok": False, "missing": "要看谁"})


if __name__ == "__main__":
    unittest.main()
