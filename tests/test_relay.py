"""Passing messages on: who gets what, what is said when it fails, taking back, reminders for someone else."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from butler.agent_core import SessionStore
from butler.agent_tools import ButlerTools
from butler.backend import LiveBackend
from butler.identity import PeopleStore, PersonRegistry
from butler.message_store import MessageStore
from butler.permissions import PermissionStore
from butler.relay import RelayService, RelayStore, register_relay_tool, remember_in_chat
from butler.reminders import TZ_PLUS8, ReminderScheduler, ReminderStore, register_reminder_tool
from butler.time_reader import TimeReader
from butler.waha_adapter import WahaClient, WahaTimeoutError

NOW = datetime(2026, 12, 22, 13, 0, tzinfo=TZ_PLUS8)


class _Phone:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.deleted: list[tuple[str, str]] = []
        self.error: Exception | None = None

    def send_text(self, chat_id: str, text: str) -> dict:
        if self.error:
            raise self.error
        self.sent.append((chat_id, text))
        return {"id": f"m{len(self.sent)}"}

    def delete_message(self, chat_id: str, message_id: str) -> None:
        if self.error:
            raise self.error
        self.deleted.append((chat_id, message_id))

    def lookup_phone(self, phone_id: str) -> str:
        return "77@lid" if phone_id == "60120000002@c.us" else ""


class TestRelay(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        db = Path(folder.name) / "butler.db"
        people = PeopleStore(db)
        for pid, name in (("p_ming", "阿明"), ("p_mei", "阿美"), ("p_hua", "阿华")):
            people.add_person(pid, name, "family")
        people.add_person("p_guard", "老王", "security")
        people.bind("60120000001@c.us", "p_ming")
        people.bind("60120000002@c.us", "p_mei")
        registry = PersonRegistry(people_store=people, sqlite_path=db)
        self.now = NOW
        self.phone, self.messages, self.relays = _Phone(), MessageStore(db), RelayStore(db)
        self.reminders, permissions = ReminderStore(db, now_fn=lambda: self.now), PermissionStore(db)
        self.sessions = SessionStore(str(db))
        self.backend = LiveBackend(caller="阿明", chat_id="1@lid", person_registry=registry, permission_store=permissions)
        register_reminder_tool(self.backend, self.reminders)
        register_relay_tool(
            self.backend,
            RelayService(
                store=self.relays,
                backend=self.backend,
                waha_client=self.phone,
                message_store=self.messages,
                on_sent=lambda chat, person, text: remember_in_chat(self, None, chat, person, text),
            ),
        )
        nine = {"哪天": "明天", "几点": "早上9:00"}
        self.tools = ButlerTools(self.backend, lambda: self.now, TimeReader(lambda messages, form: nine))
        self.entries: dict = {}
        for store in (people, registry, permissions, self.reminders, self.relays, self.messages, self.sessions):
            self.addCleanup(store.close)

    def tell(self, *to: str, words: str = "我到了", **more: str) -> dict:
        return self.tools.run("tell", {"action": "send", "to": list(to), "words": words, **more}, self.entries)

    def test_the_words_arrive_with_the_name_of_the_sender(self) -> None:
        self.assertTrue(self.tell("阿美")["ok"])
        self.assertEqual(self.phone.sent, [("77@lid", "阿明托我转告您：\n我到了")])
        self.assertEqual([m["status"] for m in self.messages.list_outbox()], ["sent"])

    def test_the_recipient_can_answer_in_their_own_conversation(self) -> None:
        self.tell("阿美")
        context = self.sessions.load("77@lid", "阿美").state.context
        self.assertIn("我到了", context[-1].get_text_content())

    def test_someone_without_a_number_is_said_so_and_the_others_still_get_it(self) -> None:
        result = self.tell("阿美", "阿华")
        self.assertFalse(result["ok"])
        self.assertEqual(result["not_sent"], [{"to": "阿华", "why": "还没有登记阿华的手机号码，没有送出。"}])
        self.assertEqual(len(self.phone.sent), 1)

    def test_only_the_family_can_be_chosen(self) -> None:
        tool = next(t for t in self.tools.available() if t["name"] == "tell")
        self.assertEqual(tool["input_schema"]["properties"]["to"]["items"]["enum"], ["阿美", "阿华", "不在这里面的人", "没说"])
        self.assertFalse(self.tell("不在这里面的人")["ok"])
        self.assertEqual(self.phone.sent, [])

    def test_the_group_is_offered_once_it_is_set(self) -> None:
        self.relays.family_group = "9@g.us"
        self.assertTrue(self.tell("大家（家庭群）")["ok"])
        self.assertEqual(self.phone.sent, [("9@g.us", "阿明托我跟大家说：\n我到了")])

    def test_everybody_and_the_group_is_one_message_to_the_group(self) -> None:
        self.relays.family_group = "9@g.us"
        everybody = [name for _, name in self.backend.relay.recipients()]
        self.assertGreater(len(everybody), 2)
        self.assertTrue(self.tell(*everybody)["ok"])
        self.assertEqual([chat for chat, _ in self.phone.sent], ["9@g.us"])
        self.phone.sent.clear()
        self.tell("阿美", "大家（家庭群）")
        self.assertEqual(len(self.phone.sent), 2)

    def test_nothing_is_sent_without_words(self) -> None:
        self.assertEqual(self.tell("阿美", words="没说"), {"ok": False, "missing": "要说什么"})
        self.assertEqual(self.phone.sent, [])

    def test_a_failure_is_never_called_sent(self) -> None:
        for error, why in ((RuntimeError("down"), "没有发出去"), (WahaTimeoutError("slow"), "没能确认")):
            self.phone.error = error
            result = self.tell("阿美")
            self.assertFalse(result["ok"])
            self.assertIn(why, result["not_sent"][0]["why"])
        self.assertEqual([m["status"] for m in self.messages.list_outbox()], ["failed", "unconfirmed"])

    def sent(self) -> list[str]:
        """The messages the form offers to take back."""
        return next(t for t in self.tools.available() if t["name"] == "tell")["input_schema"]["properties"]["which"]["enum"]

    def test_take_back(self) -> None:
        self.tell("阿美")
        back = {"action": "take_back", "which": self.sent()[0]}
        self.assertTrue(self.tools.run("tell", back, self.entries)["ok"])
        self.assertEqual(self.phone.deleted, [("77@lid", "m1")])
        self.assertEqual(self.tools.run("tell", back, self.entries)["missing"], "要撤回哪一条")
        self.assertEqual(len(self.phone.deleted), 1)

    def test_only_what_was_really_sent_can_be_taken_back(self) -> None:
        form = lambda: next(t for t in self.tools.available() if t["name"] == "tell")["input_schema"]["properties"]
        self.assertEqual(form()["action"]["enum"], ["send", "look"])
        self.assertNotIn("which", form())
        self.tell("阿美", words="买鸡蛋")
        self.assertEqual(form()["action"]["enum"], ["send", "look", "take_back"])
        self.assertRegex(self.sent()[0], r"^1\. 给阿美的（\d\d-\d\d \d\d:\d\d）$")
        self.assertIn("missing", self.tools.run("tell", {"action": "take_back"}, self.entries))
        self.assertEqual(self.phone.deleted, [])

    def test_looking_at_what_was_sent_sends_and_takes_back_nothing(self) -> None:
        self.assertEqual(self.tools.run("tell", {"action": "look"}, {})["sent_before"], "还没有替对方发过信息")
        self.tell("阿美")
        self.tell("阿美", words="买鸡蛋")
        self.tools.run("tell", {"action": "take_back", "which": self.sent()[1]}, self.entries)
        sent, deleted, later = len(self.phone.sent), len(self.phone.deleted), {}
        seen = self.tools.run("tell", {"action": "look", "to": ["阿美"], "words": "没说"}, later)["sent_before"]
        self.assertEqual([(m["to"], m["words"], m.get("now")) for m in seen], [("阿美", "买鸡蛋", None), ("阿美", "我到了", "已撤回")])
        self.assertEqual((len(self.phone.sent), len(self.phone.deleted)), (sent, deleted))
        to_another = self.tools.run("tell", {"action": "look", "to": ["阿华"], "words": "没说"}, {})["sent_before"]
        self.assertEqual(to_another, "还没有替对方发过信息给阿华")
        self.backend.caller = "阿美"
        self.assertEqual(self.tools.run("tell", {"action": "look"}, {})["sent_before"], "还没有替对方发过信息")

    def test_whatsapp_is_given_the_whole_number_of_the_message(self) -> None:
        client, asked = WahaClient(base_url="http://127.0.0.1:1", api_key="x"), []
        client._request = lambda method, path, *a, **k: asked.append((method, path))
        client.delete_message("77@lid", "3EB0A")
        self.assertEqual(asked, [("DELETE", "/api/default/chats/77%40lid/messages/true_77%40lid_3EB0A")])

    def test_nobody_takes_back_what_another_person_said(self) -> None:
        self.tell("阿美")
        self.backend.caller = "阿美"
        self.assertFalse(self.backend.execute("relay_message", {"relay_id": 1})["ok"])
        self.assertEqual(self.phone.deleted, [])

    def test_a_reminder_goes_to_the_person_it_is_for(self) -> None:
        args = {"action": "add", "text": "看医生", "when": "明天早上九点", "whom": "阿美"}
        result = self.tools.run("reminder", args, self.entries)
        self.assertEqual(result["reminder"]["whom"], "阿美")
        self.now = NOW + timedelta(days=1)
        scheduler = ReminderScheduler(
            reminder_store=self.reminders, waha_client=self.phone, message_store=self.messages, now_fn=lambda: self.now
        )
        self.now = datetime(2026, 12, 23, 9, 0, tzinfo=TZ_PLUS8)
        scheduler.tick()
        self.assertEqual(self.phone.sent, [("77@lid", "⏰ 时候到了：看医生（阿明让我提醒的）")])

    def test_who_is_reminded_is_asked_with_the_family_in_sight(self) -> None:
        asked: list[list[dict]] = []

        def fill(messages: list[dict], form: dict) -> dict:
            if "谁" not in form["properties"]:
                return {"哪天": "明天", "几点": "早上9:00"}
            asked.append(messages)
            return {"事": "看医生", "谁": "阿美"}

        self.tools.times = TimeReader(fill)
        self.backend.current_goal = "明天早上九点叫阿美看医生"
        result = self.tools.run("reminder", {"action": "add", "text": "看医生", "when": "明天早上九点"}, self.entries)
        self.assertEqual(result["reminder"]["whom"], "阿美")
        self.assertIn("家里人：阿美、阿华。", asked[0][0]["content"])
        chosen = {json.loads(m["content"])["谁"] for m in asked[0] if m["role"] == "assistant"}
        self.assertEqual(chosen, {"自己", "阿美", "阿华"})

    def test_a_reminder_for_someone_without_a_number_is_not_kept(self) -> None:
        args = {"action": "add", "text": "看医生", "when": "明天早上九点", "whom": "阿华"}
        self.assertIn("没有登记", self.tools.run("reminder", args, self.entries)["error"])
        self.assertEqual(self.reminders.list_all_rows(), [])


if __name__ == "__main__":
    unittest.main()
