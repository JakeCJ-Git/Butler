"""Visitor passes as the family and the guard at the gate meet them.

Written by the reviewer. The builder may not change this file.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

from butler.identity import PeopleStore
from butler.reminders import TZ_PLUS8
from butler.visitors import VisitorPassService, VisitorPassStore


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ_PLUS8)


class TestPassesFamily(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "butler.db"
        self.now = _at(22, 14)
        people = PeopleStore(db)
        self.addCleanup(people.close)
        people.add_person("p_owner", "阿伟", "owner")
        people.add_person("p_mei", "阿美", "family")
        people.add_person("p_guard", "老王", "security")
        store = VisitorPassStore(db, now_fn=lambda: self.now)
        self.addCleanup(store.close)
        self.passes = VisitorPassService(store, people_store=people, now_fn=lambda: self.now)

    def _give(self, who: str, name: str, first: datetime, last: datetime, plate: str = "WXY 1234") -> dict[str, Any]:
        return self.passes.issue(who, name=name, car_plate=plate, valid_from=first, valid_until=last)

    def _seen(self, who: str) -> list[str]:
        return [p["name"] for p in self.passes.list_passes(who)["passes"]]

    def test_a_word_is_no_identity(self) -> None:
        for word in ("owner", "family", "security", "OWNER", "阿伟", "", None):
            self.assertFalse(self._give(word, "混进来的", _at(22, 0), _at(22, 23))["ok"], word)  # type: ignore[arg-type]
            self.assertFalse(self.passes.list_passes(word)["ok"], word)
        self.assertEqual(self._seen("p_owner"), [])

    def test_guest_for_three_days_is_let_in_on_each_of_them(self) -> None:
        self.assertTrue(self._give("p_mei", "表弟", _at(23, 0), _at(25, 23, 59))["ok"])
        for day, seen in ((22, []), (23, ["表弟"]), (24, ["表弟"]), (25, ["表弟"]), (26, [])):
            self.now = _at(day, 12)
            self.assertEqual(self._seen("p_guard"), seen, day)
            self.assertEqual(self.passes.check_plate("p_guard", "wxy-1234")["allowed"], bool(seen), day)
        self.now = _at(22, 12)
        self.assertEqual(self._seen("p_mei"), ["表弟"])  # the family sees who is coming

    def test_guest_without_a_car(self) -> None:
        self.assertTrue(self._give("p_owner", "外婆", _at(22, 0), _at(22, 23), plate="")["ok"])
        self.assertEqual(self._seen("p_guard"), ["外婆"])
        for nothing in ("", " ", "-"):
            self.assertFalse(self.passes.check_plate("p_guard", nothing)["allowed"])

    def test_guard_sees_only_what_the_gate_needs(self) -> None:
        self._give("p_mei", "水电工", _at(22, 9), _at(22, 18))
        shown = self.passes.list_passes("p_guard")["passes"][0]
        self.assertLessEqual(set(shown), {"pass_id", "name", "car_plate", "valid_from", "valid_until"})
        for denied in (self._give("p_guard", "朋友", _at(22, 0), _at(22, 23)), self.passes.revoke("p_guard", shown["pass_id"])):
            self.assertFalse(denied["ok"])
        self.assertEqual(self._seen("p_guard"), ["水电工"])

    def test_over_or_taken_back_is_gone_at_once(self) -> None:
        given = self._give("p_owner", "送货", _at(22, 13), _at(22, 15))
        self.now = _at(22, 15, 1)
        self.assertEqual((self._seen("p_guard"), self._seen("p_owner")), ([], []))
        given = self._give("p_owner", "朋友", _at(22, 13), _at(22, 23))
        self.assertTrue(self.passes.revoke("p_mei", given["pass"]["pass_id"])["ok"])
        self.assertEqual((self._seen("p_guard"), self.passes.check_plate("p_guard", "WXY1234")["allowed"]), ([], False))

    def test_impossible_times_are_refused(self) -> None:
        for first, last in ((_at(24, 0), _at(23, 0)), (_at(20, 0), _at(21, 0))):
            self.assertFalse(self._give("p_owner", "谁", first, last)["ok"])


if __name__ == "__main__":
    unittest.main()
