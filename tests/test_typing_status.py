"""The customer sees "typing" shortly after writing and until the answer arrives."""

import time
import unittest
from types import SimpleNamespace

from butler.waha_adapter import create_waha_server
from butler.identity import PeopleStore, PersonRegistry
from butler.message_store import MessageStore

DELAY = 0.1


class Client:
    def __init__(self, broken=False):
        self.events, self.broken = [], broken

    def _note(self, kind, chat_id):
        self.events.append((kind, chat_id, time.monotonic()))

    def start_typing(self, chat_id):
        self._note("typing", chat_id)
        if self.broken:
            raise RuntimeError("no typing status")

    def stop_typing(self, chat_id):
        self._note("stop", chat_id)

    def send_text(self, chat_id, text):
        self._note(text, chat_id)
        return {"id": "m"}


class TypingStatusTests(unittest.TestCase):
    def run_messages(self, *messages, thinking=0.0, broken=False, stt=None):
        people = PeopleStore(":memory:")
        people.add_person("p1", "甲", "family")
        store, registry, client = MessageStore(":memory:"), PersonRegistry(people_store=people), Client(broken)
        client.download_media = lambda url: b"x"

        def answer(text, **_):
            time.sleep(thinking)
            return SimpleNamespace(final_output="answer", final_whiteboard=None)

        start = time.monotonic()
        for i, extra in enumerate(messages):
            store.enqueue_inbox({"wa_msg_id": f"w{i}", "chat_id": "c1", "chat_type": "dm", "sender_id": "s",
                                 "person_id": "p1", "caller_name": "甲", "text": "hi", **extra})
        server = create_waha_server(port=0, waha_client=client, controller=SimpleNamespace(run=answer), stt=stt,
                                    people_store=people, person_registry=registry, message_store=store,
                                    typing_delay=DELAY)
        try:
            self.assertTrue(server.wait_until_idle(10))
            time.sleep(0.1)
        finally:
            server.server_close()
            for item in (store, registry, people):
                item.close()
        return start, client.events

    def test_typing_starts_after_the_delay_and_ends_with_the_reply(self):
        start, events = self.run_messages({}, thinking=0.5)
        self.assertEqual(sorted(e[0] for e in events), ["answer", "stop", "typing"])
        self.assertEqual(events[0][0], "typing")
        self.assertGreaterEqual(events[0][2] - start, DELAY * 0.9)
        self.assertLess(events[0][2] - start, 0.45)

    def test_an_instant_reply_still_shows_typing_first(self):
        _, events = self.run_messages({})
        reply = next(e for e in events if e[0] == "answer")
        self.assertEqual(events[0][0], "typing")
        self.assertGreaterEqual(reply[2] - events[0][2], DELAY * 0.8)

    def test_each_message_gets_its_own_status(self):
        _, events = self.run_messages({}, {})
        self.assertEqual([e[0] for e in events if e[0] != "stop"], ["typing", "answer", "typing", "answer"])

    def test_the_reply_is_sent_when_the_status_fails(self):
        _, events = self.run_messages({}, broken=True)
        self.assertIn("answer", [e[0] for e in events])

    def test_group_voice_that_is_not_for_the_bot_shows_nothing(self):
        stt = SimpleNamespace(transcribe_bytes=lambda *a, **k: SimpleNamespace(text="我们去吃饭吧"))
        _, events = self.run_messages(
            {"chat_type": "group", "text": "", "is_voice": True, "media_url": "http://x/a.ogg"}, stt=stt)
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
