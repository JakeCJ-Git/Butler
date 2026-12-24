"""Consent for a private paper and own settings, without a model."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta

from butler.agent_tools import _DRAFTS
from butler.consent import ConsentService, ConsentStore, register_consent
from butler.permissions import PermissionStore
from exams.own import _CHATS, _Own
from exams.schedule_talk import NOW


class TestOwn(unittest.TestCase):
    def setUp(self) -> None:
        self.own = _Own("http://127.0.0.1:9", "none")
        self.addCleanup(self.own.close)
        self.backend = self.own.world.fx.backend

    def as_(self, who: str) -> None:
        self.backend.caller, self.backend.chat_id = who, _CHATS[who]

    def ask(self, title: str = "小芳的护照") -> dict:
        self.as_("阿明")
        docs = self.own.files.service.choices("")
        doc_id = next(d["doc_id"] for name, d in docs.items() if name.startswith(title))
        return self.backend.execute("vault_send", {"doc_id": doc_id, "to": "dm"})

    def answer(self, who: str, yes: bool) -> dict:
        self.as_(who)
        ids = [r["request_id"] for r in self.backend.consent.waiting()] or [1]
        return self.backend.execute("consent_answer", {"ids": ids, "yes": yes})

    def test_asked_once_and_sent_after_a_restart(self) -> None:
        self.assertEqual(self.ask()["status"], "waiting_owner")
        self.ask()
        self.assertEqual(len(self.own.world.phone.sent), 1)
        store = ConsentStore(self.own.world.fx.db_path, now_fn=self.own.now)
        self.addCleanup(store.close)
        service = self.backend.consent
        register_consent(self.backend, ConsentService(store=store, backend=self.backend, vault=service.vault, relay=service.relay))
        self.assertTrue(self.answer("小芳", True)["ok"])
        self.assertEqual([chat for chat, _ in self.own.papers()], [_CHATS["阿明"]])

    def test_ends_after_24_hours_and_says_so(self) -> None:
        self.ask()
        self.own.clock = NOW + timedelta(hours=25)
        self.assertFalse(self.answer("小芳", True)["ok"])
        self.backend.consent.expire()
        self.backend.consent.expire()
        self.assertEqual(self.own.papers(), [])
        self.assertEqual(len(self.own.world.phone.sent), 2)

    def test_two_waiting_questions_are_both_named(self) -> None:
        for doc_id, label in (("doc_1", "护照"), ("doc_2", "出生证")):
            self.backend.consent.store.add("p_owner", "p_fam", doc_id, label)
        self.as_("小芳")
        tool = next(t for t in self.own.world.ctrl.tools.available() if t["name"] == "consent")
        self.assertEqual(len(tool["input_schema"]["properties"]["which"]["items"]["enum"]), 3)  # both, or not said
        result = self.own.world.ctrl.tools.run("consent", {"answer": "可以给"}, {})
        self.assertIn("missing", result)
        self.assertEqual(self.own.papers(), [])

    def _offered(self, last_said: str = "") -> dict:
        return next(t for t in self.own.world.ctrl.tools.available({}, last_said) if t["name"] == "consent")

    def test_a_bare_yes_counts_only_right_after_the_question(self) -> None:
        self.ask()
        question = self.own.world.phone.sent[0][1]
        self.as_("小芳")
        run = self.own.world.ctrl.tools.run
        self._offered("几点提醒你？")
        self.assertIn("missing", run("consent", {"answer": "可以给", "which": ["没说是哪一份"]}, {}))
        self.assertEqual(self.own.papers(), [])
        self.assertNotIn("which", self._offered(question)["input_schema"]["properties"])
        self.assertTrue(run("consent", {"answer": "可以给"}, {})["ok"])
        self.assertEqual([chat for chat, _ in self.own.papers()], [_CHATS["阿明"]])

    def test_a_yes_after_a_day_is_understood_and_sends_nothing(self) -> None:
        self.ask()
        question = self.own.world.phone.sent[0][1]
        self.own.clock = NOW + timedelta(hours=25)
        self.backend.consent.expire()
        self.as_("小芳")
        self._offered(question)
        self.assertIn("过了一天", self.own.world.ctrl.tools.run("consent", {"answer": "可以给"}, {})["error"])
        self.assertEqual(self.own.papers(), [])
        self.assertNotIn("consent", [t["name"] for t in self.own.world.ctrl.tools.available({}, "几点了")])

    def test_with_two_waiting_a_bare_yes_is_for_the_last_one(self) -> None:
        self.ask()
        self.backend.consent.store.add("p_owner", "p_fam", "doc_other", "出生证")
        self.as_("小芳")
        self._offered(self.own.world.phone.sent[0][1])
        self.assertTrue(self.own.world.ctrl.tools.run("consent", {"answer": "可以给", "which": ["没说是哪一份"]}, {})["ok"])
        self.assertEqual([r["label"] for r in self.backend.consent.waiting()], ["出生证"])

    def test_one_message_switches_one_notice_on_and_another_off(self) -> None:
        self.as_("阿明")
        self.own.world.ctrl.tools.run("notice", {"action": "change", "where": "我个人收的通知", "changes": [{"kind": "早报（07:00）", "to": "打开"}, {"kind": "门铃提醒", "to": "关掉"}]}, {})
        self.assertTrue(self.own.notices.is_enabled("p_owner", "morning"))
        self.assertFalse(self.own.notices.is_enabled("p_owner", "doorbell"))

    def test_switching_off_ones_own_says_that_the_group_still_gets_it(self) -> None:
        self.as_("小芳")
        result = self.own.world.ctrl.tools.run("notice", {"action": "change", "where": "我个人收的通知", "changes": [{"kind": "低电量提醒", "to": "关掉"}]}, {})
        self.assertIn("本来就关着", result["did"])
        self.assertIn("还会照样发", result["did"])
        self.assertTrue(self.own.notices.house_enabled("low_battery"))

    def test_nobody_is_asked_about_papers_in_a_group(self) -> None:
        self.ask()
        self.as_("小芳")
        self.backend.chat_type = "group"
        self.assertNotIn("consent", [t["name"] for t in self.own.world.ctrl.tools.available()])

    def test_somebody_else_cannot_say_yes(self) -> None:
        self.ask()
        self.assertFalse(self.answer("阿明", True)["ok"])
        self.assertEqual(self.own.papers(), [])
        self.assertNotIn("consent", [t["name"] for t in self.own.world.ctrl.tools.available()])

    def test_ones_own_paper_asks_nobody(self) -> None:
        self.as_("小芳")
        which = [n for n in self.own.files.service.choices("") if n.startswith("阿明的护照")]  # only the other one picked
        self.own.world.ctrl.tools.run("file", {"action": "send", "whose": "我", "which": which, "to": "dm"}, {})
        self.assertEqual(self.own.world.phone.sent, [])
        self.assertEqual([chat for chat, _ in self.own.papers()], [_CHATS["小芳"]])

    def test_family_cannot_change_house_or_roles(self) -> None:
        self.as_("小芳")
        before = self.own.state()
        for args in ({"action": "set_house_notice", "kinds": ["low_battery"], "on": False}, {"action": "set_role", "person_id": "p_fam", "role": "owner"}):
            self.assertEqual(self.backend.execute("access_manage", args)["status"], "no_permission")
        self.assertEqual(self.own.state(), before)

    def test_who_may_is_told_and_nothing_changes(self) -> None:
        room, mine, others, role = "别人能不能开我房间的设备", "我的位置给不给家人看", "我要开别人房间的设备", "某个人在家里的身份"
        people, before = self.backend.people_store, self.own.state()
        ask = lambda what, who="对方自己": self.own.world.ctrl.tools.run("allow", {"what": what, "who": who, "action": "look"}, {})["now"]
        self.as_("阿明")
        self.assertIn("没有人", ask(room))
        self.assertEqual(ask(role, "小芳"), "小芳的身份现在是家人")
        self.assertIn("看得到", ask(mine))
        self.as_("小芳")
        self.assertIn("阿明（屋主", ask(room))
        self.assertIn("没有人开放", ask(others))
        self.assertEqual(self.own.state(), before)
        people.lend_room("p_fam", "p_owner", "2099-01-02T18:00:00+08:00")
        self.assertIn("阿明（到01月02日 18:00为止）", ask(others))
        self.as_("阿明")
        self.assertIn("小芳（到01月02日 18:00为止）", ask(room))

    def test_a_house_from_before_may_ask_too(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            old = PermissionStore(db_path=f"{folder}/old.db")
            with old._conn as conn:  # written before there was anything to ask
                conn.execute("DELETE FROM role_permissions WHERE tool = 'settings_manage' AND action = 'access'")
                conn.execute("DELETE FROM permission_meta WHERE key = 'seeded:settings_manage.access'")
            old.close()
            new = PermissionStore(db_path=f"{folder}/old.db")
            self.addCleanup(new.close)
            self.assertTrue(new.is_allowed("family", "settings_manage", "access"))
            self.assertFalse(new.is_allowed("security", "settings_manage", "access"))
            new.close()

    def test_room_is_changed_only_after_yes(self) -> None:
        self.as_("阿明")
        tools, entries = self.own.world.ctrl.tools, {}
        tools.times = None  # for how long is read by the model, which is not here
        result = tools.run("allow", {"what": "别人能不能开我房间的设备", "who": "小芳", "action": "on"}, entries)
        self.assertIn("read_back", result)
        self.assertEqual(self.own.state()["rooms"]["p_fam"], set())
        self.assertIn(_DRAFTS, entries)
        tools.run("schedule_save", {"answer": "对"}, entries)
        self.assertEqual(self.own.state()["rooms"]["p_fam"], {"p_owner"})


if __name__ == "__main__":
    unittest.main()
