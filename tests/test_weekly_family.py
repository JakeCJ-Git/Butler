"""The owner's weekly report and the nightly suggestions, on turns stored the way the live butler stores them.

Written by the reviewer. The builder may not change this file.
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime
from typing import Any

import tests.test_notices_family as first
from butler.feedback import FeedbackStore
from butler.history_store import ChatHistoryStore
from butler.memories import MemoryStore
from butler.nightly import weekly_counts
from butler.notices import NoticeService
from tests.test_notices_family import _at

OWNER, MEI, GROUP = "60110000001@c.us", "60110000002@c.us", "120363000000000001@g.us"
OK, NOT = '{"ok": true}', '{"ok": false, "error": "没有成功"}'
ASKED = "没有存。缺：时间。请问对方。"


class TestWeeklyFamily(unittest.TestCase):
    _restart_service = first.TestNoticesFamily._restart_service
    _on = first.TestNoticesFamily._on
    _minutes = first.TestNoticesFamily._minutes

    def setUp(self) -> None:
        first.TestNoticesFamily.setUp(self)  # type: ignore[arg-type]
        self.history = ChatHistoryStore(self.db_path)
        self.feedback = FeedbackStore(self.db_path, now_fn=self.clock)
        self.memories = MemoryStore(self.db_path, now_fn=self.clock)
        for store in (self.history, self.feedback, self.memories):
            self.addCleanup(store.close)
        self.before: dict[str, list[dict[str, str]]] = {}
        self.count = 0

    def _service(self, *, notice_store: Any = None) -> NoticeService:
        return NoticeService(
            store=notice_store or self.notice_store, people_store=self.people_store, person_registry=self.registry,
            waha_client=self.waha, message_store=self.msg_store, ha_client=self.ha, calendar_store=self.cal_store,
            reminder_store=self.rem_store, list_store=self.list_store, vault_store=self.vault_store,
            location_store=self.loc_store, history_store=self.history, feedback_store=self.feedback,
            memory_store=self.memories, now_fn=self.clock,
        )

    def _said(self, at: datetime, said: str, *calls: tuple[str, str, str], chat: str = OWNER, speaker: str = "阿伟", intent: str = "home") -> None:
        """One turn. As on the live butler every turn carries the whole conversation before it once more."""
        talk = self.before.setdefault(chat, [])
        talk.append({"role": "user", "content": said})
        for name, action, answer in calls:
            talk.append({"role": "tool_call", "content": json.dumps({"name": name, "arguments": {"action": action}}, ensure_ascii=False)})
            talk.append({"role": "tool_response", "content": answer})
        talk.append({"role": "assistant", "content": "好的。"})
        self.count += 1
        self.history.append_turn(
            chat_id=chat, chat_type="group" if chat == GROUP else "dm", wa_msg_id=f"m{self.count}", speaker=speaker, source="text",
            said=said, model="butler-text:4b",
            sample={"intent": intent, "tools": [], "messages": [{"role": "system", "content": "你是 Butler"}, *talk]},
        )
        with self.history._lock, self.history._conn:
            self.history._conn.execute("UPDATE model_turns SET ts_iso = ? WHERE wa_msg_id = ?", (at.isoformat(timespec="seconds"), f"m{self.count}"))

    def _week(self) -> None:
        """Monday 21 to Sunday 27 December 2026: 4 done, 3 not done, 1 cannot, 1 asked back, 2 small talk."""
        self._said(_at(18, 9), "上个星期的事", ("home", "on", OK))  # before this week
        self._said(_at(21, 9), "开冷气", ("home", "on", OK))
        self._said(_at(21, 10), "关灯和风扇", ("home", "off", OK), ("home", "off", OK))
        self._said(_at(21, 11), "在吗", intent="")
        self._said(_at(22, 9), "开门口的灯", ("home", "on", NOT))
        self._said(_at(22, 10), "关掉大厅的电视", ("home", "off", NOT), ("home", "off", OK))  # the second try did it
        self._said(_at(22, 11), "帮我叫车", ("cannot", "", OK), intent="cannot")
        self._said(_at(23, 9), "提醒我收衣服", ("reminder", "add", ASKED), intent="reminder")
        self._said(_at(23, 10), "晚上八点", ("reminder", "add", OK), intent="reminder")
        self._said(_at(24, 9), "开灯，关风扇", ("home", "on", OK), ("home", "off", NOT))  # half of it is not done
        self._said(_at(24, 10), "阿美的秘密愿望", ("list", "add", NOT), chat=MEI, speaker="阿美", intent="list")
        self._said(_at(25, 10), "今天好热", chat=GROUP, speaker="阿华", intent="")

    def _weekly(self) -> NoticeService:
        self.notice_store.weekly_report_at = (6, 20, 0)  # Sunday 20:00, set by the owner
        svc = self._service()
        self._on(svc, "weekly_report")
        return svc

    def test_every_sentence_counts_once(self) -> None:
        self._week()
        counts = weekly_counts(self.history, since=_at(21, 0), until=_at(27, 20))
        self.assertEqual(
            {k: counts[k] for k in ("total", "done", "not_done", "cannot", "asked", "talk")},
            {"total": 11, "done": 4, "not_done": 3, "cannot": 1, "asked": 1, "talk": 2},
        )

    def test_the_owner_sees_what_did_not_work_and_no_secret(self) -> None:
        self._week()
        self.feedback.save_feedback(speaker_person_id="p_mei", speaker_name="阿美", chat_id=MEI, chat_type="dm", message="阿美的私下意见")
        svc = self._weekly()
        self.clock.now = _at(27, 20)
        svc.tick()
        self._minutes(svc, 5)
        self.assertEqual([c for c, _ in self.waha.sent], [OWNER])
        text = self.waha.sent[0][1]
        for said in ("开门口的灯", "开灯，关风扇", "帮我叫车"):
            self.assertEqual(text.count(said), 1, text)
        for hidden in ("秘密", "私下", "上个星期", "关掉大厅的电视", "开冷气"):
            self.assertNotIn(hidden, text)

    def test_off_until_the_owner_wants_it_and_says_when(self) -> None:
        self._week()
        svc = self._service()
        self.clock.now = _at(27, 20)
        self._minutes(svc, 200)
        self.assertEqual(self.waha.sent, [])
        self._on(svc, "weekly_report")
        self._minutes(svc, 3)
        self.assertEqual(self.waha.sent, [])  # nobody said on which day and at what time
        item = next(i for i in svc.owner_overview()["items"] if i["kind"] == "weekly_report")
        self.assertFalse(item["active"])
        for kind in ("weekly_report", "nightly_tidy"):
            self.assertFalse(svc.set_person_notice(actor_person_id="p_owner", target_person_id="p_mei", kind=kind, enabled=True)["ok"])

    def test_a_week_is_told_once_also_after_a_bad_sunday(self) -> None:
        self._week()
        svc = self._weekly()
        self.waha.fail_chats = {OWNER}
        self.clock.now = _at(27, 20)
        svc.tick()
        self._minutes(svc, 10)
        self.waha.fail_chats = set()
        self.notice_store.close()
        svc = self._restart_service()
        self.clock.now = _at(28, 9)
        svc.tick()
        self._minutes(svc, 5)
        self.assertEqual(len(self.waha.sent), 1)

    def _remember(self, *texts: str, person: str = "p_owner", name: str = "阿伟", visibility: str = "family") -> None:
        for text in texts:
            self.memories.save_memory(owner_person_id=person, owner_name=name, visibility=visibility, kind="note", text=text)

    def _tidy(self) -> NoticeService:
        self.notice_store.nightly_tidy_at = (22, 0)
        svc = self._service()
        self._on(svc, "nightly_tidy")
        return svc

    def test_the_same_suggestion_is_not_repeated_every_night(self) -> None:
        self._remember("车停在B2", "车停在 B2。", "小芳不吃辣")
        svc = self._tidy()
        for day in (23, 24, 25):
            self.clock.now = _at(day, 22)
            svc.tick()
            self._minutes(svc, 3)
        self.assertEqual(len(self.waha.sent), 1, self.waha.sent)
        self.assertIn("B2", self.waha.sent[0][1])
        self._remember("小芳不吃辣")
        self.clock.now = _at(26, 22)
        svc.tick()
        self.assertEqual(len(self.waha.sent), 2)
        self.assertIn("不吃辣", self.waha.sent[1][1])
        self.assertNotIn("B2", self.waha.sent[1][1])

    def test_two_different_things_are_not_double(self) -> None:
        self._remember("小芳不吃辣", "小芳不吃虾", "车停在B2", "车停在B3", "备用钥匙在鞋柜", "备用钥匙不在鞋柜")
        svc = self._tidy()
        self.clock.now = _at(23, 22)
        svc.tick()
        self.assertEqual(self.waha.sent, [])

    def test_private_things_of_others_are_not_mentioned_and_nothing_changes(self) -> None:
        self._remember("阿美的秘密", "阿美的秘密", person="p_mei", name="阿美", visibility="private")
        self._remember("车停在B2", "车停在B2")
        rows = "SELECT memory_id, text, deleted FROM memories ORDER BY memory_id"
        before = [tuple(r) for r in self.memories._conn_or_raise().execute(rows)]
        svc = self._tidy()
        self.clock.now = _at(23, 22)
        svc.tick()
        self.assertEqual(len(self.waha.sent), 1)
        self.assertNotIn("秘密", self.waha.sent[0][1])
        self.assertEqual([tuple(r) for r in self.memories._conn_or_raise().execute(rows)], before)


if __name__ == "__main__":
    unittest.main()
