"""Who is calling the butler in a group: its name, a mention picked from the list, or a reply to what it wrote."""

import unittest
from typing import Any

from butler.message_store import MessageStore
from butler.waha_adapter import parse_waha_webhook

from . import test_house_answers as answers

_ME = {"id": "60110000009@c.us", "lid": "777000111@lid", "pushName": "Our Butler"}


def _event(body: str, me: Any = _ME, **more: Any) -> dict[str, Any]:
    return {"event": "message", "me": me, "payload": {"id": "m1", "from": "1@g.us", "participant": "5@lid", "body": body, **more}}


class CallTests(unittest.TestCase):
    def test_a_picked_mention_is_the_name(self) -> None:
        for tag in ("@60110000009", "@777000111"):
            parsed = parse_waha_webhook(_event(f"{tag} 在吗"))
            assert parsed is not None
            self.assertEqual((True, "@管家 在吗"), (parsed["for_bot"], parsed["text"]))

    def test_the_name_without_the_sign(self) -> None:
        parsed = parse_waha_webhook(_event("管家，开灯"))
        assert parsed is not None
        self.assertTrue(parsed["for_bot"])

    def test_family_talk_and_a_mention_of_somebody_else_are_left_alone(self) -> None:
        self.assertIsNone(parse_waha_webhook(_event("今晚吃什么")))
        self.assertIsNone(parse_waha_webhook(_event("@888 在吗")))
        self.assertIsNone(parse_waha_webhook(_event("@888 在吗", me=None)))

    def test_its_own_message_is_known_in_both_spellings(self) -> None:
        store = MessageStore(":memory:")
        self.addCleanup(store.close)
        for sent_as in ("3EB0AA", "true_1@g.us_3EB0BB_9@lid"):
            store.finish_outbox(store.begin_outbox("1@g.us", "好了"), "sent", wa_msg_id=sent_as)
        for quoted, ours in (("3EB0AA", True), ("3EB0BB", True), ("true_1@g.us_3EB0AA", True), ("3EB0", False), ("", False)):
            self.assertIs(ours, store.is_ours("1@g.us", quoted), quoted)
        self.assertFalse(store.is_ours("2@g.us", "3EB0AA"))


class ReplyTests(answers.HouseCase):
    _bridge, _post, _quote = answers.TestAnswers._bridge, answers.TestAnswers._post, answers.TestAnswers._quote

    def test_a_reply_to_the_butler_goes_on_talking_with_it(self) -> None:
        bridge = self._bridge(self._washing())
        store = bridge.server.message_store
        store.finish_outbox(store.begin_outbox(answers._GROUP, "大厅灯开了"), "sent", wa_msg_id="3EB0CC")
        self._quote(bridge, "那关掉吧", "3EB0CC")
        self._quote(bridge, "收到", "wamid_1")  # a house notice: seen, nothing to answer
        self._quote(bridge, "哈哈", "3EB0DD")  # somebody else's message
        self.assertEqual(["那关掉吧"], [c["goal"] for c in self.butler.calls])

    def test_the_tag_is_taken_off_like_an_envelope(self) -> None:
        bridge = self._bridge(self._washing())
        for said, heard in (("@管家 说话", "说话"), ("开灯，@管家", "开灯"), ("管家在吗", "管家在吗"), ("@管家", "@管家")):
            self._quote(bridge, said, "")
            self.assertEqual(heard, self.butler.calls[-1]["goal"])


if __name__ == "__main__":
    unittest.main()
