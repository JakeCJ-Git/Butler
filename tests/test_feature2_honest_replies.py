"""Keeping the model loaded, and which tools a backend really has."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from typing import Any

from butler import app
from butler.backend import LiveBackend
from butler.history_store import ChatHistoryStore
from butler.identity import PeopleStore, PersonRegistry
from butler.llm import OllamaClient, parse_keep_alive
from butler.waha_adapter import WahaClient


class TestAvailableTools(unittest.TestCase):
    def test_only_what_is_connected_is_available(self) -> None:
        self.assertEqual(LiveBackend().available_tools(), frozenset())
        reg = PersonRegistry.default_household()
        self.addCleanup(reg.close)
        hs = ChatHistoryStore(db_path=":memory:")
        self.addCleanup(hs.close)
        wired = LiveBackend(person_registry=reg, history_store=hs, chat_id="chat_1")
        self.assertEqual(wired.available_tools(), frozenset({"config_propose", "history_search"}))
        wired.register("reminder_manage", lambda a: {"ok": True}, read_actions=("list",), readback=lambda a, r: True)
        self.assertIn("reminder_manage", wired.available_tools())


class TestModelStaysLoaded(unittest.TestCase):
    def test_parse_keep_alive(self) -> None:
        self.assertIsNone(parse_keep_alive(None))
        self.assertIsNone(parse_keep_alive(""))
        self.assertEqual(parse_keep_alive("-1"), -1)
        self.assertEqual(parse_keep_alive("0"), 0)
        self.assertEqual(parse_keep_alive(300), 300)
        self.assertEqual(parse_keep_alive("30m"), "30m")

    def test_embedding_sends_keep_alive(self) -> None:
        captured: list[tuple[str, dict[str, Any]]] = []

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                captured.append((self.path, body))
                resp = {"embeddings": [[0.1, 0.2] for _ in body.get("input", [])]}
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            client = OllamaClient(base_url=url, keep_alive="30m")
            client.embed(["hello"], model="qwen3-embedding:0.6b", num_gpu=0)

            self.assertEqual([(path, body["keep_alive"]) for path, body in captured], [("/api/embed", "30m")])
        finally:
            srv.shutdown()
            th.join(timeout=5.0)
            srv.server_close()

    def test_app_warms_up_before_the_ready_line(self) -> None:
        # Verify app.load_app_settings picks up BUTLER_OLLAMA_KEEP_ALIVE and calls warm_up before printing started
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            ps = PeopleStore(data_dir / "butler.db")
            ps.add_person("u1", "主人", "owner")
            ps.close()
            env_file = Path(td) / ".env"
            env_file.write_text("", encoding="utf-8")
            s_def = app.load_app_settings(
                env={"BUTLER_DATA_DIR": str(data_dir), "BUTLER_WEBHOOK_PORT": "0", "WHATSAPP_HOOK_HMAC_KEY": "k"},
                env_file=env_file,
            )
            self.assertEqual(s_def.ollama_keep_alive, "-1")
            s_custom = app.load_app_settings(
                env={"BUTLER_DATA_DIR": str(data_dir), "BUTLER_WEBHOOK_PORT": "0", "WHATSAPP_HOOK_HMAC_KEY": "k", "BUTLER_OLLAMA_KEEP_ALIVE": "15m"},
                env_file=env_file,
            )
            self.assertEqual(s_custom.ollama_keep_alive, "15m")

            events: list[str] = []

            class _WarmCtrl:
                def __init__(self) -> None:
                    self.sandbox = LiveBackend()

                def warm_up(self) -> dict[str, bool]:
                    events.append("warm_up")
                    return {"model_loaded": True}

            stop_ev = threading.Event()
            out_buf = StringIO()

            def _wait_and_stop() -> None:
                while "Butler 已启动" not in out_buf.getvalue():
                    threading.Event().wait(0.02)
                events.append("started")
                stop_ev.set()

            stopper_th = threading.Thread(target=_wait_and_stop, daemon=True)
            stopper_th.start()
            with redirect_stdout(out_buf):
                rc = app.run_app(
                    s_custom,
                    waha_client=WahaClient(base_url="http://127.0.0.1:9"),
                    controller=_WarmCtrl(),
                    stt=object(),
                    stop_event=stop_ev,
                )
            stopper_th.join(timeout=5.0)
            self.assertEqual(rc, 0)
            self.assertEqual(events, ["warm_up", "started"])


if __name__ == "__main__":
    unittest.main()
