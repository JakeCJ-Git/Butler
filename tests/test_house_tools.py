"""Changing a visitor pass, the guard's note, and searching what was said before."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from butler.backend import LiveBackend
from butler.history_store import ChatHistoryStore
from butler.identity import PeopleStore, PersonRegistry
from butler.permissions import PermissionStore
from butler.reminders import TZ_PLUS8
from butler.visitors import VisitorPassService, VisitorPassStore, register_visitor_pass_tool

NOW = datetime(2026, 12, 22, 14, 0, tzinfo=TZ_PLUS8)
GUARD, FAMILY = "60120003333@c.us", "60120002222@c.us"


class TestHouseTools(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "butler.db"
        self.people = PeopleStore(self.db)
        self.addCleanup(self.people.close)
        self.people.add_person("p_mei", "阿美", "family")
        self.people.add_person("p_guard", "老王", "security")
        self.people.bind(FAMILY, "p_mei")
        self.people.bind(GUARD, "p_guard")
        store = VisitorPassStore(self.db, now_fn=lambda: NOW)
        self.addCleanup(store.close)
        self.service = VisitorPassService(store, people_store=self.people, now_fn=lambda: NOW)

    def _issue(self, name: str, first: str, last: str) -> str:
        done = self.service.issue("p_mei", name=name, car_plate="", valid_from=first, valid_until=last)
        return done["pass"]["pass_id"]

    def test_tool_changes_a_pass_and_reads_it_back(self) -> None:
        registry = PersonRegistry(people_store=self.people, sqlite_path=self.db)
        self.addCleanup(registry.close)
        backend = LiveBackend(caller="阿美", person_registry=registry)
        register_visitor_pass_tool(backend, self.service)
        pass_id = self._issue("Raju", "2026-12-23T15:00:00+08:00", "2026-12-23T18:00:00+08:00")
        done = backend.execute("visitor_pass_manage", {"action": "change", "pass_id": pass_id, "car_plate": "abc 1"})
        self.assertTrue(done["ok"], done)
        self.assertEqual((done["pass"]["name"], done["pass"]["car_plate"]), ("Raju", "ABC 1"))
        self.assertEqual(done["pass"]["valid_until"], "2026-12-23T18:00:00+08:00")

    def test_guard_is_told_today_only(self) -> None:
        self._issue("今天晚上", "2026-12-22T20:00:00+08:00", "2026-12-22T22:00:00+08:00")
        self._issue("明天", "2026-12-23T10:00:00+08:00", "2026-12-23T12:00:00+08:00")
        note = self.service.guard_note(GUARD)
        self.assertIn("今天晚上，没有登记车牌，20:00–22:00", note)
        self.assertNotIn("明天", note)
        self.assertEqual(self.service.guard_note(FAMILY), "")
        self.assertEqual(self.service.guard_note("60129999999@c.us"), "")

    def test_a_seeded_database_gets_the_new_action_and_keeps_what_was_taken_away(self) -> None:
        old = PermissionStore(self.db)
        old.remove_permission("family", "visitor_pass_manage", "change")
        old.remove_permission("family", "visitor_pass_manage", "revoke")
        with old._conn as conn:  # as seeded before there was a change
            conn.execute("DELETE FROM permission_meta WHERE key = 'seeded:visitor_pass_manage.change'")
        old.close()
        new = PermissionStore(self.db)
        self.addCleanup(new.close)
        self.assertTrue(new.is_allowed("family", "visitor_pass_manage", "change"))
        self.assertFalse(new.is_allowed("family", "visitor_pass_manage", "revoke"))

    def test_chinese_phrase_is_found_and_the_question_itself_is_not(self) -> None:
        history = ChatHistoryStore(self.db)
        self.addCleanup(history.close)
        history.append("a", "妈生日的餐厅我订了 Sushi Zen", ts_iso="2026-12-18T12:00:00+08:00")
        history.append("a", "之前订了哪一家餐厅", ts_iso="2026-12-22T14:00:00+08:00")
        history.append("b", "别人的餐厅", ts_iso="2026-12-18T12:00:00+08:00")
        backend = LiveBackend(chat_id="a", history_store=history)
        backend.current_goal = "之前订了哪一家餐厅"
        found = backend.execute("history_search", {"query": "订餐厅的事"})["matches"]
        self.assertEqual([m["body"] for m in found], ["妈生日的餐厅我订了 Sushi Zen"])


    def test_found_by_meaning_far_back_and_each_message_is_read_once(self) -> None:
        history = ChatHistoryStore(self.db)
        self.addCleanup(history.close)
        history.append("a", "the plumber comes on Friday", ts_iso="2026-01-02T12:00:00+08:00")
        for n in range(300):
            history.append("a", f"闲话 {n}", ts_iso="2026-12-18T12:00:00+08:00")
        history.append("b", "plumber of another chat", ts_iso="2026-01-02T12:00:00+08:00")
        read: list[str] = []

        def embed(texts: list[str]) -> list[list[float]]:
            read.extend(texts)
            return [[1.0, 0.0] if "plumber" in t or t == "水管工" else [0.0, 1.0] for t in texts]

        history.read_meaning(embed)  # as at the start of the app
        for _ in range(2):
            found = history.search("a", "水管工", embed_fn=embed)["matches"]
            self.assertEqual([m["body"] for m in found], ["the plumber comes on Friday"])
        self.assertEqual(len(read), 302 + 2)  # both chats at the start, then only the two questions


if __name__ == "__main__":
    unittest.main()
