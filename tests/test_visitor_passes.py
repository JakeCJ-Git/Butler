"""Persistence and edge-case tests for visitor passes."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from butler.identity import PeopleStore, PersonRecord
from butler.reminders import TZ_PLUS8
from butler.visitors import VisitorPassService, VisitorPassStore


class _Clock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


class VisitorPassTests(unittest.TestCase):
    def test_persistence_across_restart_and_empty_name_rejected(self) -> None:
        clock = _Clock(datetime(2026, 12, 23, 12, 0, tzinfo=TZ_PLUS8))
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            db_path = Path(tmp) / "passes.db"
            people = PeopleStore(db_path)
            owner = people.add_person("p_owner", "阿伟", "owner")
            mom = people.add_person("p_mom", "阿美", "family")
            guard = people.add_person("p_guard", "老王", "security")
            store1 = VisitorPassStore(db_path, now_fn=clock.now)
            svc1 = VisitorPassService(store1, people_store=people, now_fn=clock.now)

            self.assertEqual(
                svc1.issue(mom, name="", car_plate="AAA1", valid_until="2026-12-23T18:00+08:00")["error"],
                "invalid_input",
            )
            self.assertEqual(
                svc1.issue(mom, name="Bob", valid_until="not-a-date")["error"],
                "invalid_input",
            )
            self.assertEqual(
                svc1.issue(PersonRecord("p_out", "路人", "outsider"), name="Bob", valid_until="2026-12-23T18:00+08:00")[
                    "error"
                ],
                "forbidden",
            )

            p1 = svc1.issue(
                mom,
                name="水管工",
                car_plate="KLA 5566",
                valid_from="2026-12-23T10:00+08:00",
                valid_until="2026-12-23T18:00+08:00",
            )["pass"]
            p2 = svc1.issue(
                owner,
                name="步行表姨",
                valid_from="2026-12-24T09:00+08:00",
                valid_until="2026-12-24T21:00+08:00",
            )["pass"]
            p3 = svc1.issue(owner, name="临时改期", valid_until="2026-12-23T21:00+08:00")["pass"]
            svc1.revoke(owner, p3["pass_id"])
            store1.close()

            store2 = VisitorPassStore(db_path, now_fn=clock.now)
            svc2 = VisitorPassService(store2, people_store=people, now_fn=clock.now)
            try:
                guard_day1 = svc2.list_passes(guard)
                self.assertTrue(guard_day1["ok"])
                self.assertEqual([p["pass_id"] for p in guard_day1["passes"]], [p1["pass_id"]])
                self.assertEqual(
                    set(guard_day1["passes"][0]),
                    {"pass_id", "name", "car_plate", "valid_from", "valid_until"},
                )

                fam_day1 = svc2.list_passes(mom)
                self.assertEqual([p["pass_id"] for p in fam_day1["passes"]], [p1["pass_id"], p2["pass_id"]])

                clock.current = datetime(2026, 12, 24, 10, 0, tzinfo=TZ_PLUS8)
                guard_day2 = svc2.list_passes(guard)
                self.assertEqual([p["pass_id"] for p in guard_day2["passes"]], [p2["pass_id"]])
                self.assertEqual(guard_day2["passes"][0]["car_plate"], "")
            finally:
                store2.close()
                people.close()


if __name__ == "__main__":
    unittest.main()
