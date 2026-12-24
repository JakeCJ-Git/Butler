"""A picture from a camera: who may see which, what happens without a picture, and the admin commands."""

from __future__ import annotations

import contextlib
import io
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from butler import camera as camera_module
from butler.admin import main as admin
from butler.app import load_app_settings
from butler.camera import CameraService, CameraStore, register_camera_tool

from .test_agent_home import NOW, _HomeFixture

_JPEG = b"\xff\xd8\xff\xe0frame\xff\xd9"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if "slow" in self.path:
            time.sleep(0.6)
        body = b"<html>not a picture</html>" if "text" in self.path else _JPEG
        with contextlib.suppress(OSError):
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


class TestCamera(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.fx = _HomeFixture(tmp.name)
        self.addCleanup(self.fx.close)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.sent: list[tuple[str, str]] = []
        self.store = CameraStore(self.fx.db_path)
        self.addCleanup(self.store.close)
        self.store.add("门口", stream="porch")
        self.store.add("书房", stream="study", owner_person_id="p_owner")
        self.store.add("厨房", stream="text")
        self.store.add("后院", stream="slow")
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.service = CameraService(store=self.store, backend=self.fx.backend, url=self.url, waha_client=self, now_fn=lambda: NOW)
        register_camera_tool(self.fx.backend, self.service)

    def send_file(self, chat_id: str, data: bytes, **kwargs: Any) -> None:
        self.sent.append((chat_id, kwargs["caption"]))

    def look(self, *names: str) -> dict[str, Any]:
        return self.fx.tools.run("camera", {"which": list(names)}, {})

    def offered(self) -> list[str]:
        form = next((t for t in self.fx.tools.available() if t["name"] == "camera"), None)
        return form["input_schema"]["properties"]["which"]["items"]["enum"] if form else []

    def test_the_picture_goes_to_the_chat_with_the_time(self) -> None:
        result = self.look("门口")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.sent, [("1@c.us", "门口 · 12-22 13:00")])

    def test_who_is_offered_which_camera(self) -> None:
        self.assertIn("书房", self.offered())
        self.fx.backend.caller = "小芳"
        self.assertNotIn("书房", self.offered())
        self.assertFalse(self.look("书房")["ok"])
        self.fx.backend.caller = "路人"
        self.assertEqual(self.offered(), [])
        self.assertFalse(self.look("门口")["ok"])
        self.assertEqual(self.sent, [])

    def test_security_sees_no_camera(self) -> None:
        guard = self.fx.reg.find_person("阿明")
        with patch.object(self.fx.reg, "find_person", return_value=type(guard)(**{**guard.__dict__, "role": "security"})):
            self.assertEqual(self.service.visible(), [])

    def test_a_private_camera_stays_out_of_a_group(self) -> None:
        self.fx.backend.chat_type, self.fx.backend.chat_id = "group", "9@g.us"
        result = self.look("书房", "门口")
        self.assertFalse(result["ok"])
        self.assertIn("私聊", result["error"])
        self.assertEqual([caption.split()[0] for _, caption in self.sent], ["门口"])

    def test_a_body_that_is_no_picture_is_not_sent(self) -> None:
        result = self.look("厨房")
        self.assertIn("厨房", result["error"])
        self.assertEqual(self.sent, [])

    def test_a_time_out_is_told_and_nothing_is_sent(self) -> None:
        with patch.object(camera_module, "FRAME_TIMEOUT_SECONDS", 0.1):
            result = self.look("后院")
        self.assertIn("后院", result["error"])
        self.assertEqual(self.sent, [])

    def test_without_an_address_there_are_no_cameras(self) -> None:
        self.service.url = ""
        self.assertEqual(self.offered(), [])
        self.assertEqual(load_app_settings({}, env_file=Path("no-such-file")).go2rtc_url, "")
        self.assertEqual(load_app_settings({"BUTLER_GO2RTC_URL": self.url}, env_file=Path("no-such-file")).go2rtc_url, self.url)


class TestCameraAdmin(unittest.TestCase):
    def test_add_list_remove(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            db = str(Path(folder) / "butler.db")

            def run(*args: str) -> tuple[int, str]:
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    code = admin(["--db", db, *args], env={}, env_file=Path(folder) / "none")
                return code, out.getvalue()

            self.assertEqual(run("cameras", "add", "门口", "porch", "--room", "玄关")[0], 0)
            self.assertIn("porch", run("cameras", "list")[1])
            self.assertEqual(run("cameras", "add", "书房", "study", "--owner", "p_nobody")[0], 1)
            self.assertEqual(run("cameras", "add", "书房")[0], 2)
            self.assertEqual(run("cameras", "remove", "门口")[0], 0)
            self.assertEqual(run("cameras", "remove", "门口")[0], 1)


if __name__ == "__main__":
    unittest.main()
