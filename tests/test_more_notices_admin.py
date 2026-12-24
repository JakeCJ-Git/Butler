"""The admin commands of the six newer notices, and what one round costs when there is nothing to tell."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

import tests.test_more_notices as more
from butler.admin import main
from butler.notices import NOTICE_KINDS, NoticeStore


class TestMoreNoticesAdmin(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.db = str(Path(tmp.name) / "butler.db")

    def _run(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["--db", self.db, "notices", *args])
        return code, out.getvalue()

    def _store(self) -> NoticeStore:
        store = NoticeStore(self.db)
        self.addCleanup(store.close)
        return store

    def test_every_setting_has_its_command(self) -> None:
        for command in (
            ("on", "drum_clean"),
            ("on", "lint_filter"),
            ("empty-room", "主卧浴室", "binary_sensor.bath_presence"),
            ("empty-room", "书房", "binary_sensor.study_presence", "30"),
            ("drum", "sensor.washer_cycle", "25"),
            ("filter", "7", "10:00"),
            ("tomorrow", "20:30"),
        ):
            self.assertEqual(self._run(*command)[0], 0, command)
        store = self._store()
        self.assertEqual([(r["room"], r["minutes"]) for r in store.empty_rooms], [("主卧浴室", 20), ("书房", 30)])
        self.assertEqual(store.drum_clean, {"entity_id": "sensor.washer_cycle", "at": 25})
        self.assertEqual(store.lint_filter_at, (6, 10, 0))
        self.assertEqual(store.tomorrow_at, (20, 30))
        self.assertTrue(store.house_enabled("drum_clean") and store.house_enabled("lint_filter"))
        listed = self._run("list")[1]
        for part in ("binary_sensor.study_presence", "sensor.washer_cycle", "星期 7 10:00", "20:30"):
            self.assertIn(part, listed)
        self.assertEqual(self._run("filter-runs", "sensor.dryer_phase", "Finished", "2")[0], 0)
        self.assertEqual((store.lint_filter_at, store.lint_filter_runs), (None, {"entity_id": "sensor.dryer_phase", "state": "Finished", "runs": 2}))
        self.assertIn("每烘干 2 次", self._run("list")[1])
        self.assertEqual(self._run("empty-room", "书房", "off")[0], 0)
        self.assertEqual([r["room"] for r in store.empty_rooms], ["主卧浴室"])

    def test_a_wrong_value_changes_nothing(self) -> None:
        for command in (
            ("empty-room", "书房", "sensor.not_a_seat"),
            ("drum", "sensor.washer_cycle", "0"),
            ("filter", "8", "10:00"),
            ("filter-runs", "sensor.dryer_phase", "Finished", "0"),
            ("tomorrow", "25:00"),
        ):
            self.assertEqual(self._run(*command)[0], 1, command)
        store = self._store()
        self.assertEqual((store.empty_rooms, store.drum_clean, store.lint_filter_at, store.tomorrow_at), ([], None, None, (21, 0)))


class TestOneRound(unittest.TestCase):
    _service_ = more.TestMoreNotices._service_
    _service = more.TestMoreNotices._service
    _on = more.TestMoreNotices._on
    _set = more.TestMoreNotices._set
    setUp = more.TestMoreNotices.setUp

    def test_everything_on_and_nothing_to_tell_reads_the_states_once(self) -> None:
        svc = self._service()
        for kind in NOTICE_KINDS:
            self._on(svc, kind)
        self.notice_store.empty_rooms = [{"room": "主卧浴室", "sensor": more._SEAT, "minutes": 20}]
        self.notice_store.drum_clean = {"entity_id": more._CYCLE, "at": 25}
        self.notice_store.lint_filter_at = (6, 10, 0)
        self.loc_store.set("p_owner", "person.owner", False)
        self.cal_store.set_family_calendar("calendar.family")
        self._set(more._SEAT, "on")
        self._set("person.owner", "home")
        reads: list[int] = []
        real = self.ha.get_states
        self.ha.get_states = lambda: (reads.append(1), real())[1]  # type: ignore[method-assign]
        svc.tick()
        self.assertEqual((len(reads), self.waha.sent), (1, []))

    def test_the_overview_names_what_is_missing(self) -> None:
        svc = self._service()
        self._on(svc, "shopping_leave", "p_mei")
        missing = {i["kind"]: i["missing_settings"] for i in svc.owner_overview()["items"]}
        self.assertEqual(missing["empty_room"], ["empty_rooms"])
        self.assertEqual(missing["drum_clean"], ["drum_clean"])
        self.assertEqual(missing["lint_filter"], ["lint_filter_at"])
        self.assertEqual(missing["shopping_leave"], ["locations"])
        self.assertEqual(missing["tomorrow"], [])


if __name__ == "__main__":
    unittest.main()
