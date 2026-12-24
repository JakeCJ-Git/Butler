"""Blue ticks: the person sees that the butler has taken the message up."""

import time
import unittest
from unittest.mock import patch

from butler.waha_adapter import WahaClient

from . import test_typing_status as typing


class SeenTests(unittest.TestCase):
    def run_with(self, *messages: dict, seen=None) -> tuple[list, list]:
        calls: list = []
        with patch.object(typing.Client, "send_seen", seen or (lambda self, *args: calls.append(args)), create=True):
            _, events = typing.TypingStatusTests().run_messages(*messages)
        return calls, events

    def test_each_message_once_with_its_id_and_writer(self) -> None:
        calls, _ = self.run_with({}, {"chat_id": "g@g.us", "sender_id": "9@lid"})
        self.assertEqual([("c1", "w0", "s", False), ("g@g.us", "w1", "9@lid", False)], sorted(calls))

    def test_a_message_without_an_id_of_whatsapp_is_left_out(self) -> None:
        self.assertEqual([], self.run_with({"wa_msg_id": "auto:1"})[0])

    def test_the_answer_waits_for_no_tick(self) -> None:
        def slow(self, *args) -> None:
            time.sleep(1)
            raise RuntimeError("no ticks")

        start = time.monotonic()
        _, events = self.run_with({}, seen=slow)
        self.assertLess(next(e[2] for e in events if e[0] == "answer") - start, 1)

    def test_what_is_sent(self) -> None:
        client, sent = WahaClient("http://x"), []
        client._request = lambda method, path, body, timeout=None: sent.append((path, body))
        client.send_seen("5@lid", "false_5@lid_A", "5@lid")
        client.send_seen("1@g.us", "false_1@g.us_B_9@lid", "9@lid", voice=True)
        self.assertEqual(["/api/sendSeen"] * 3, [path for path, _ in sent])
        self.assertEqual(["read", "read", "played"], [body["type"] for _, body in sent])
        self.assertNotIn("participant", sent[0][1])
        self.assertEqual("9@lid", sent[1][1]["participant"])


if __name__ == "__main__":
    unittest.main()
