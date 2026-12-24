"""The second model is asked only while the local one does not answer or fails, and not at all when it is not set up."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ollama import ResponseError

from butler.agent_core import LocalModel, SecondModel, _openai_messages
from butler.app import load_app_settings

_KEY = "invented-key-123"


class _Server:
    """Answers in Ollama's or in OpenAI's shape and keeps what it was asked."""

    def __init__(self, status: int = 200) -> None:
        self.asked: list[tuple[str, dict, str]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.asked.append((self.path, body, self.headers.get("Authorization") or ""))
                message = {"role": "assistant", "content": '{"a": 1}'}
                if self.path == "/api/chat":
                    reply = {"model": "m", "message": message, "done": True}
                else:
                    reply = {"choices": [{"message": message, "finish_reason": "stop"}]}
                data = json.dumps(reply if status == 200 else {"error": f"no, {_KEY}"}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _closed_port() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


def _model(base_url: str, second: SecondModel | None) -> LocalModel:
    return LocalModel(model="m", base_url=base_url, num_ctx=8192, keep_alive=-1, second=second)


class SecondModelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.local, self.cloud = _Server(), _Server()
        self.addCleanup(self.local.close)
        self.addCleanup(self.cloud.close)
        self.second = SecondModel(self.cloud.url + "/v1", _KEY, "cloud-model")
        self.messages = [{"role": "user", "content": "你好"}]

    def test_without_settings_nothing_changes(self) -> None:
        self.assertEqual(_model(self.local.url, None).fill(self.messages, {"type": "object"}), {"a": 1})
        self.assertEqual((len(self.local.asked), len(self.cloud.asked)), (1, 0))

    def test_not_asked_while_the_first_answers_and_the_request_is_the_same(self) -> None:
        _model(self.local.url, None).fill(self.messages, {"type": "object"})
        _model(self.local.url, self.second).fill(self.messages, {"type": "object"})
        self.assertEqual(self.local.asked[0], self.local.asked[1])
        self.assertEqual(self.cloud.asked, [])

    def test_takes_over_every_kind_of_request_and_leaves_the_first_alone(self) -> None:
        model = _model(_closed_port(), self.second)
        with self.assertLogs("butler.agent_core", "WARNING") as logs:
            self.assertEqual(model.fill(self.messages, {"type": "object"}), {"a": 1})
            asyncio.run(model.choose_one("好", {"A": "是", "B": "否"}))
            asyncio.run(model.intents("你好", []))
        self.assertEqual(len(self.cloud.asked), 3)
        path, body, key = self.cloud.asked[0]
        self.assertEqual((path, body["model"], key), ("/v1/chat/completions", "cloud-model", f"Bearer {_KEY}"))
        self.assertEqual(body["response_format"]["json_schema"]["schema"], {"type": "object"})
        said = "\n".join(logs.output)
        self.assertEqual(said.count("did not answer"), 1)  # not tried again for every request
        self.assertIn("second model cloud-model answered", said)
        self.assertNotIn(_KEY, said)

    def _failing(self, status: int) -> str:
        server = _Server(status=status)
        self.addCleanup(server.close)
        return server.url

    def test_a_server_error_goes_to_the_second(self) -> None:
        for ask in (
            lambda model: model.fill(self.messages, {"type": "object"}),
            lambda model: asyncio.run(model.choose_one("好", {"A": "是", "B": "否"})),
        ):
            before = len(self.cloud.asked)
            with self.assertLogs("butler.agent_core", "WARNING"):
                ask(_model(self._failing(500), SecondModel(self.cloud.url + "/v1", _KEY, "cloud-model")))
            self.assertEqual(len(self.cloud.asked), before + 1)

    def test_a_wrong_request_does_not_go_to_the_second(self) -> None:
        model = _model(self._failing(400), self.second)
        with self.assertRaises(ResponseError):
            model.fill(self.messages, {"type": "object"})
        with self.assertRaises(ResponseError):
            asyncio.run(model.choose_one("好", {"A": "是"}))
        self.assertEqual(self.cloud.asked, [])

    def test_without_settings_a_server_error_is_raised_as_before(self) -> None:
        model = _model(self._failing(500), None)
        with self.assertRaises(ResponseError):
            model.fill(self.messages, {"type": "object"})
        with self.assertRaises(ResponseError):
            asyncio.run(model.choose_one("好", {"A": "是"}))
        self.assertEqual(self.cloud.asked, [])

    def test_the_key_is_in_no_error(self) -> None:
        wrong = _Server(status=401)
        self.addCleanup(wrong.close)
        with self.assertRaises(RuntimeError) as caught, self.assertLogs("butler.agent_core", "WARNING"):
            _model(_closed_port(), SecondModel(wrong.url, _KEY, "x")).fill(self.messages, {"type": "object"})
        self.assertNotIn(_KEY, str(caught.exception))
        env = {"BUTLER_FALLBACK_KEY": _KEY}
        self.assertNotIn(_KEY, repr(load_app_settings(env=env, env_file="no-such-file")))

    def test_calls_and_results_keep_together(self) -> None:
        call = {"function": {"name": "f", "arguments": {"a": "好"}}}
        history = [{"role": "assistant", "content": "", "tool_calls": [call, call]}]
        history += [{"role": "tool", "tool_name": "f", "content": "ok"}] * 2
        sent = _openai_messages(history)
        self.assertEqual([c["id"] for c in sent[0]["tool_calls"]], [sent[1]["tool_call_id"], sent[2]["tool_call_id"]])
        self.assertEqual(sent[0]["tool_calls"][0]["function"]["arguments"], '{"a": "好"}')


if __name__ == "__main__":
    unittest.main()
