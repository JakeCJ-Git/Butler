"""End-to-end tests for Feature 1: WhatsApp identity, reliable bridge, inbox/outbox, admin & app."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from butler import admin, app
from butler.backend import LiveBackend
from butler.controller import RunTrace
from butler.history_store import ChatHistoryStore
from butler.identity import PeopleStore, PersonRegistry, normalize_whatsapp_id
from butler.message_store import MessageStore
from butler.voice import TranscriptResult
from butler.waha_adapter import WahaClient, create_waha_server, verify_webhook_hmac

_LATIN_RE = re.compile(r"[A-Za-z]")
_REPO_ROOT = Path(__file__).resolve().parent.parent


def _sign(raw_body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()


def _post_webhook(
    port: int,
    payload: dict[str, Any],
    *,
    hmac_key: str | None = None,
    signature_override: str | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if signature_override is not None:
        headers["X-Webhook-Hmac"] = signature_override
    elif hmac_key is not None:
        headers["X-Webhook-Hmac"] = _sign(raw, hmac_key)
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/waha/webhook",
        data=raw,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        finally:
            exc.close()
        return exc.code, json.loads(body) if body else {}


def _run_admin_capture(args: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = admin.main(args)
    return code, out.getvalue(), err.getvalue()


def _read_all_db_bytes(db_path: Path) -> bytes:
    chunks: list[bytes] = []
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            chunks.append(p.read_bytes())
    return b"\n".join(chunks)


class _FakeWahaHttpServer:
    """Real HTTP fake WAHA server supporting sendText, lids lookup, and media download."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sent: list[dict[str, Any]] = []
        self.reactions: list[dict[str, Any]] = []
        self.reaction_fail = False
        self.lid_requests: list[str] = []
        self.lid_map: dict[str, str | None] = {}
        self.lid_status_code: int = 200
        self.send_mode: str = "ok"  # ok | fail | timeout
        self.send_timeout_delay: float = 0.8
        self.media_bytes: dict[str, bytes] = {}
        self.media_fail: bool = False
        self.msg_counter: int = 0
        self.start_session_bodies: list[dict[str, Any]] = []

        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def _write_json(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                if path.startswith("/api/files/"):
                    if parent.media_fail:
                        self._write_json(500, {"error": "media failed"})
                        return
                    data = parent.media_bytes.get(path, b"FAKE_AUDIO_OGG")
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/ogg")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return

                parts = path.split("/")
                # /api/{session}/lids/{encoded_lid}
                if len(parts) == 5 and parts[1] == "api" and parts[3] == "lids":
                    raw_encoded = parts[4]
                    decoded_lid = urllib.parse.unquote(raw_encoded)
                    with parent.lock:
                        parent.lid_requests.append(path)
                        status_code = parent.lid_status_code
                        pn = parent.lid_map.get(decoded_lid)
                    if status_code != 200:
                        self._write_json(status_code, {"error": "lid lookup failed"})
                        return
                    self._write_json(200, {"lid": decoded_lid, "pn": pn})
                    return

                self._write_json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/api/sessions/start":
                    with parent.lock:
                        parent.start_session_bodies.append(body)
                    self._write_json(200, {"name": body.get("name"), "status": "STARTING"})
                    return
                if self.path in ("/api/sendText", "/api/sendImage", "/api/sendFile"):
                    with parent.lock:
                        mode = parent.send_mode
                        delay = parent.send_timeout_delay
                        parent.msg_counter += 1
                        seq = parent.msg_counter
                    if mode == "timeout":
                        time.sleep(delay)
                        try:
                            self._write_json(200, {"id": f"late_{seq}"})
                        except OSError:
                            pass
                        return
                    if mode == "fail":
                        self._write_json(500, {"error": "send failed"})
                        return
                    wa_id = f"true_{body.get('chatId')}_{seq}"
                    with parent.lock:
                        parent.sent.append(
                            {
                                "chatId": body.get("chatId"),
                                "text": body.get("text") or body.get("caption", ""),
                                "file": body.get("file"),
                                "as_photo": self.path == "/api/sendImage",
                                "wa_msg_id": wa_id,
                                "api_key": self.headers.get("X-Api-Key", ""),
                            }
                        )
                    self._write_json(200, {"id": wa_id})
                    return
                self._write_json(404, {"error": "not found"})

            def do_PUT(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
                if self.path != "/api/reaction" or parent.reaction_fail:
                    self._write_json(500, {"error": "no"})
                    return
                parent.reactions.append(body)
                self._write_json(200, {})

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5.0)
        self.server.server_close()


class _FakeController:
    def __init__(self, handler_fn: Any = None) -> None:
        self.sandbox = LiveBackend()
        self.handler_fn = handler_fn
        self.lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self.active = 0
        self.max_concurrent = 0

    def run(
        self,
        goal: str,
        *,
        now_str: str | None = None,
        caller: str | None = None,
        chat_type: str | None = None,
    ) -> RunTrace:
        with self.lock:
            self.active += 1
            if self.active > self.max_concurrent:
                self.max_concurrent = self.active
            start_sandbox = (self.sandbox.caller, self.sandbox.chat_id)
        try:
            if self.handler_fn is not None:
                output = self.handler_fn(goal, caller, chat_type, self.sandbox.chat_id)
            else:
                output = f"收到：{caller}|{chat_type}|{self.sandbox.chat_id}|{goal}"
            end_sandbox = (self.sandbox.caller, self.sandbox.chat_id)
            with self.lock:
                self.calls.append(
                    {
                        "goal": goal,
                        "caller": caller,
                        "chat_type": chat_type,
                        "start_sandbox": start_sandbox,
                        "end_sandbox": end_sandbox,
                    }
                )
            return RunTrace(mode="native", goal=goal, status="final_answer", final_output=output)
        finally:
            with self.lock:
                self.active -= 1


class _StubSTT:
    def __init__(self, text: str = "开灯", error: Exception | None = None) -> None:
        self.text = text
        self.error = error

    def transcribe_bytes(self, data: bytes, suffix: str = ".ogg") -> TranscriptResult:
        if self.error is not None:
            raise self.error
        return TranscriptResult(
            text=self.text,
            language="zh",
            language_probability=0.99,
            duration_s=1.0,
            latency_ms=10.0,
            model_name="stub",
        )


class _BridgeFixture:
    def __init__(
        self,
        db_path: Path,
        fake_waha: _FakeWahaHttpServer,
        controller: _FakeController,
        *,
        stt: Any = None,
        voice_folder: Path | None = None,
        hmac_key: str = "test-hmac-secret",
        client_timeout: float = 5.0,
        visitors: Any = None,
    ) -> None:
        """`visitors(client, messages)` builds the desk for people outside the family."""
        self.db_path = db_path
        self.people = PeopleStore(db_path)
        self.registry = PersonRegistry(people_store=self.people, sqlite_path=db_path)
        self.history = ChatHistoryStore(db_path=db_path)
        self.messages = MessageStore(db_path=db_path)
        self.client = WahaClient(
            base_url=fake_waha.base_url,
            api_key="fake-api-key",
            session="default",
            timeout=client_timeout,
        )
        self.server = create_waha_server(
            host="127.0.0.1",
            port=0,
            waha_client=self.client,
            controller=controller,
            person_registry=self.registry,
            history_store=self.history,
            people_store=self.people,
            message_store=self.messages,
            stt=stt,
            voice_folder=voice_folder,
            webhook_hmac_key=hmac_key,
            require_hmac=bool(hmac_key),
            visitors=visitors(self.client, self.messages) if visitors else None,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def __enter__(self) -> _BridgeFixture:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if getattr(self, "_closed", False):
            return
        self._closed = True
        self.server.shutdown()
        self.thread.join(timeout=5.0)
        self.server.server_close()
        self.messages.close()
        self.history.close()
        self.registry.close()
        self.people.close()


class TestFeature1PeopleAdminAndLiveBinding(unittest.TestCase):
    def test_admin_cli_crud_phone_normalization_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"

            # Valid adds
            rc, out, err = _run_admin_capture(
                ["--db", str(db), "people", "add", "u_alpha", "测试甲", "owner", "--room", "书房"]
            )
            self.assertEqual(rc, 0, err)
            self.assertIn("已添加成员", out)

            rc, out, err = _run_admin_capture(
                ["--db", str(db), "people", "add", "u_guard", "测试保安", "security"]
            )
            self.assertEqual(rc, 0, err)

            # Invalid role -> non-zero + Chinese error
            rc, out, err = _run_admin_capture(
                ["--db", str(db), "people", "add", "u_bad", "测试坏", "admin"]
            )
            self.assertNotEqual(rc, 0)
            self.assertIn("角色必须是", err)

            # Duplicate id -> non-zero + Chinese error
            rc, out, err = _run_admin_capture(
                ["--db", str(db), "people", "add", "u_alpha", "重复", "family"]
            )
            self.assertNotEqual(rc, 0)
            self.assertIn("已存在", err)

            # Bad phone -> non-zero + Chinese error
            rc, out, err = _run_admin_capture(["--db", str(db), "bind", "not-a-phone", "u_alpha"])
            self.assertNotEqual(rc, 0)
            self.assertIn("手机号", err)

            # Plain phone binds as <digits>@c.us
            rc, out, err = _run_admin_capture(["--db", str(db), "bind", "+60 10-000 0001", "u_alpha"])
            self.assertEqual(rc, 0, err)
            self.assertIn("60100000001@c.us", out)

            # Also bind a second hidden @lid id to the same person
            rc, out, err = _run_admin_capture(["--db", str(db), "bind", "999000111222@lid", "u_alpha"])
            self.assertEqual(rc, 0, err)

            # List shows both WhatsApp ids
            rc, out, err = _run_admin_capture(["--db", str(db), "people", "list"])
            self.assertEqual(rc, 0, err)
            self.assertIn("60100000001@c.us", out)
            self.assertIn("999000111222@lid", out)
            self.assertIn("书房", out)

            # Unbind works; second unbind fails with Chinese message
            rc, out, err = _run_admin_capture(["--db", str(db), "unbind", "999000111222@lid"])
            self.assertEqual(rc, 0, err)
            rc, out, err = _run_admin_capture(["--db", str(db), "unbind", "999000111222@lid"])
            self.assertNotEqual(rc, 0)
            self.assertIn("没有绑定", err)

            # Subprocess check (real CLI invocation)
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            proc = subprocess.run(
                [sys.executable, "-m", "butler.admin", "--db", str(db), "people", "list"],
                cwd=str(_REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("u_alpha", proc.stdout)

            # Normalization rejects group id
            with self.assertRaises(ValueError):
                normalize_whatsapp_id("123456@g.us")

    def test_bind_while_bridge_running_and_aliases_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)
            ctrl = _FakeController()
            with _BridgeFixture(db, waha, ctrl) as fx:
                # Seed one owner so DB is populated; stranger sends first message
                fx.people.add_person("u_owner", "甲", "owner", default_room="客厅")
                fx.people.bind("601000000010@c.us", "u_owner")

                stranger_jid = "601000000020@c.us"
                code, body = _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "m_before_bind",
                            "from": stranger_jid,
                            "fromMe": False,
                            "notifyName": "访客测试",
                            "body": "未绑定时的秘密话语",
                        },
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertEqual(code, 200)
                self.assertIs(body.get("ignored"), True)
                self.assertEqual(ctrl.calls, [])
                self.assertEqual(waha.sent, [])

                # Admin CLI shows unknown sender (id, display name, timestamp)
                rc, out, _ = _run_admin_capture(["--db", str(db), "unknown"])
                self.assertEqual(rc, 0)
                self.assertIn(stranger_jid, out)
                self.assertIn("访客测试", out)

                # Add & bind WHILE bridge is still running (no restart!)
                rc, _, err = _run_admin_capture(["--db", str(db), "people", "add", "u_new", "乙", "family"])
                self.assertEqual(rc, 0, err)
                rc, _, err = _run_admin_capture(["--db", str(db), "bind", stranger_jid, "u_new"])
                self.assertEqual(rc, 0, err)

                # Unknown list is now empty
                rc, out, _ = _run_admin_capture(["--db", str(db), "unknown"])
                self.assertEqual(rc, 0)
                self.assertNotIn(stranger_jid, out)

                # PersonRegistry aliases still work with PeopleStore
                res = fx.registry.set_alias("u_owner", "家人乙", "u_new", scope="self")
                self.assertTrue(res["ok"])
                self.assertEqual(fx.registry.resolve_mention("u_owner", "家人乙").person.person_id, "u_new")

                # Next message from newly bound person is recognized immediately
                code, body = _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "m_after_bind",
                            "from": stranger_jid,
                            "fromMe": False,
                            "body": "绑定后你好",
                        },
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertEqual(code, 200)
                self.assertTrue(body.get("queued"))
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))
                self.assertEqual(len(waha.sent), 1)
                self.assertEqual(waha.sent[0]["chatId"], stranger_jid)
                self.assertIn("乙|dm|", waha.sent[0]["text"])

            # Verify pre-bind message text never entered DB files
            raw_db = _read_all_db_bytes(db)
            self.assertNotIn("未绑定时的秘密话语".encode("utf-8"), raw_db)


class TestFeature1HiddenLidAndStrangers(unittest.TestCase):
    def test_lid_resolved_remembered_and_replied_to_original_lid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)
            ctrl = _FakeController()
            with _BridgeFixture(db, waha, ctrl) as fx:
                pn = "601000000033@c.us"
                known_lid = "123456789012345@lid"
                unknown_lid = "999888777666555@lid"
                fx.people.add_person("u_one", "丙", "owner")
                fx.people.bind(pn, "u_one")

                waha.lid_map[known_lid] = pn
                waha.lid_map[unknown_lid] = None

                # First message from known @lid resolves via WAHA URL-encoded GET and remembers it
                code, body = _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {"id": "lid_1", "from": known_lid, "fromMe": False, "body": "第一句"},
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertEqual(code, 200)
                self.assertTrue(body.get("queued"))
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))
                self.assertEqual(waha.lid_requests, ["/api/default/lids/123456789012345%40lid"])
                self.assertEqual(waha.sent[0]["chatId"], known_lid)
                self.assertIn("丙", waha.sent[0]["text"])
                self.assertIn(known_lid, fx.people.get_person("u_one").wa_jids)

                # Second message from same @lid does NOT query WAHA again
                code, body = _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {"id": "lid_2", "from": known_lid, "fromMe": False, "body": "第二句"},
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertEqual(code, 200)
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))
                self.assertEqual(len(waha.lid_requests), 1)
                self.assertEqual(waha.sent[1]["chatId"], known_lid)

                # Unknown @lid where WAHA returns pn=null stays unknown
                code, body = _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "lid_unk",
                            "from": unknown_lid,
                            "fromMe": False,
                            "notifyName": "未知隐身人",
                            "body": "隐身陌生人私密文本ABCXYZ",
                        },
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertEqual(code, 200)
                self.assertIs(body.get("ignored"), True)
                self.assertEqual(len(waha.sent), 2)

                # Unknown @lid when WAHA returns HTTP 500 also stays unknown
                waha.lid_status_code = 500
                err_lid = "555444333222111@lid"
                code, body = _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {"id": "lid_err", "from": err_lid, "fromMe": False, "body": "查询报错私密文本"},
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertEqual(code, 200)
                self.assertIs(body.get("ignored"), True)
                self.assertEqual(len(waha.sent), 2)

                unk_ids = [r["wa_id"] for r in fx.people.list_unknown()]
                self.assertIn(unknown_lid, unk_ids)
                self.assertIn(err_lid, unk_ids)

            raw_db = _read_all_db_bytes(db)
            self.assertNotIn("隐身陌生人私密文本ABCXYZ".encode("utf-8"), raw_db)
            self.assertNotIn("查询报错私密文本".encode("utf-8"), raw_db)

    def test_stranger_security_and_unmentioned_group_never_store_text(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)
            ctrl = _FakeController()
            with _BridgeFixture(db, waha, ctrl) as fx:
                fx.people.add_person("u_owner", "丁", "owner")
                fx.people.bind("601000000040@c.us", "u_owner")
                fx.people.add_person("u_sec", "保安人员", "security")
                fx.people.bind("601000000041@c.us", "u_sec")

                stranger_secret = "陌生人绝密正文_STRANGER_98765"
                security_secret = "保安绝密正文_SECURITY_54321"
                group_noise = "群里无关闲聊_GROUPNOISE_11111"

                # Unbound stranger
                code, body = _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "s_1",
                            "from": "601000000099@c.us",
                            "fromMe": False,
                            "notifyName": "陌生号码",
                            "body": stranger_secret,
                        },
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertEqual(code, 200)
                self.assertIs(body.get("ignored"), True)

                # Security role treated like stranger
                code, body = _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "sec_1",
                            "from": "601000000041@c.us",
                            "fromMe": False,
                            "body": security_secret,
                        },
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertEqual(code, 200)
                self.assertIs(body.get("ignored"), True)

                # Group message without @管家
                code, body = _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "g_noise",
                            "from": "120363000000000000@g.us",
                            "participant": "601000000040@c.us",
                            "fromMe": False,
                            "body": group_noise,
                        },
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertEqual(code, 200)
                self.assertIs(body.get("ignored"), True)

                # Group message WITH @管家 from known person IS handled
                code, body = _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "g_ok",
                            "from": "120363000000000000@g.us",
                            "participant": "601000000040@c.us",
                            "fromMe": False,
                            "body": "@管家 报时",
                        },
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertEqual(code, 200)
                self.assertTrue(body.get("queued"))
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))

                self.assertEqual(len(ctrl.calls), 1)
                self.assertEqual(len(waha.sent), 1)
                self.assertEqual(waha.sent[0]["chatId"], "120363000000000000@g.us")
                # Stranger not in DB text, only id/display_name/time
                unks = fx.people.list_unknown()
                self.assertEqual(len(unks), 1)
                self.assertEqual(unks[0]["wa_id"], "601000000099@c.us")
                self.assertEqual(unks[0]["display_name"], "陌生号码")

            raw_db = _read_all_db_bytes(db)
            for forbidden in (stranger_secret, security_secret, group_noise):
                self.assertNotIn(forbidden.encode("utf-8"), raw_db)


class TestFeature1InboxOutboxAndReliability(unittest.TestCase):
    def test_duplicate_message_15_times_before_and_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)
            ctrl = _FakeController()
            payload = {
                "event": "message",
                "payload": {"id": "dup_msg_001", "from": "601000000050@c.us", "fromMe": False, "body": "只执行一次"},
            }
            with _BridgeFixture(db, waha, ctrl) as fx:
                fx.people.add_person("u_dup", "戊", "owner")
                fx.people.bind("601000000050@c.us", "u_dup")
                for _ in range(15):
                    code, _ = _post_webhook(fx.port, payload, hmac_key="test-hmac-secret")
                    self.assertEqual(code, 200)
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))
                self.assertEqual(len(ctrl.calls), 1)
                self.assertEqual(len(waha.sent), 1)
                self.assertEqual(len(fx.messages.list_inbox()), 1)

            # Restart bridge on same SQLite file and deliver the exact same message again
            with _BridgeFixture(db, waha, ctrl) as fx2:
                code, body = _post_webhook(fx2.port, payload, hmac_key="test-hmac-secret")
                self.assertEqual(code, 200)
                self.assertIs(body.get("duplicate"), True)
                self.assertTrue(fx2.server.wait_until_idle(timeout=5.0))
                self.assertEqual(len(ctrl.calls), 1)
                self.assertEqual(len(waha.sent), 1)

    def test_slow_controller_answers_webhook_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)

            def slow_fn(goal: str, caller: str, chat_type: str, chat_id: str) -> str:
                time.sleep(0.5)
                return f"慢回复：{goal}"

            ctrl = _FakeController(handler_fn=slow_fn)
            with _BridgeFixture(db, waha, ctrl) as fx:
                jid = "601000000051@c.us"
                fx.people.add_person("u_slow", "己", "owner")
                fx.people.bind(jid, "u_slow")

                t0 = time.perf_counter()
                code, body = _post_webhook(
                    fx.port,
                    {"event": "message", "payload": {"id": "slow_1", "from": jid, "fromMe": False, "body": "你好"}},
                    hmac_key="test-hmac-secret",
                )
                elapsed = time.perf_counter() - t0
                self.assertEqual(code, 200)
                self.assertTrue(body.get("queued"))
                self.assertLess(elapsed, 0.25)

                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))
                self.assertEqual(len(waha.sent), 1)
                self.assertEqual(waha.sent[0]["text"], "慢回复：你好")

    def test_two_people_10_messages_each_concurrently(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)

            def echo_fn(goal: str, caller: str, chat_type: str, chat_id: str) -> str:
                time.sleep(0.01)
                return f"{caller}|{chat_id}|{goal}"

            ctrl = _FakeController(handler_fn=echo_fn)
            with _BridgeFixture(db, waha, ctrl) as fx:
                jid_a = "601000000061@c.us"
                jid_b = "601000000062@c.us"
                fx.people.add_person("u_a", "成员甲", "owner")
                fx.people.bind(jid_a, "u_a")
                fx.people.add_person("u_b", "成员乙", "family")
                fx.people.bind(jid_b, "u_b")

                errors: list[BaseException] = []

                def sender(tag: str, jid: str) -> None:
                    try:
                        for i in range(10):
                            code, _ = _post_webhook(
                                fx.port,
                                {
                                    "event": "message",
                                    "payload": {
                                        "id": f"m_{tag}_{i}",
                                        "from": jid,
                                        "fromMe": False,
                                        "body": f"{tag}-{i}",
                                    },
                                },
                                hmac_key="test-hmac-secret",
                            )
                            if code != 200:
                                raise AssertionError(f"Expected 200 got {code}")
                    except BaseException as exc:
                        errors.append(exc)

                ta = threading.Thread(target=sender, args=("A", jid_a))
                tb = threading.Thread(target=sender, args=("B", jid_b))
                ta.start()
                tb.start()
                ta.join(timeout=10.0)
                tb.join(timeout=10.0)

                self.assertEqual(errors, [])
                self.assertTrue(fx.server.wait_until_idle(timeout=10.0))
                self.assertEqual(ctrl.max_concurrent, 1)
                self.assertEqual(len(waha.sent), 20)

                for item in waha.sent:
                    caller, chat_id, goal = item["text"].split("|")
                    self.assertEqual(item["chatId"], chat_id)
                    if goal.startswith("A-"):
                        self.assertEqual(caller, "成员甲")
                        self.assertEqual(chat_id, jid_a)
                    else:
                        self.assertEqual(caller, "成员乙")
                        self.assertEqual(chat_id, jid_b)

    def test_restart_recovers_pending_and_notifies_interrupted_without_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"
            jid = "601000000070@c.us"
            people = PeopleStore(db)
            people.add_person("u_rec", "庚", "owner")
            people.bind(jid, "u_rec")
            people.close()

            ms = MessageStore(db)
            # Simulate a crash: msg 1 was processing, msg 2 & 3 were pending, outbox 1 was sending
            _, s1 = ms.enqueue_inbox(
                {"wa_msg_id": "crash_1", "chat_id": jid, "chat_type": "dm", "sender_id": jid, "person_id": "u_rec", "caller_name": "庚", "text": "中断那条"}
            )
            ms.mark_inbox_status(s1, "processing")
            ms.enqueue_inbox(
                {"wa_msg_id": "wait_2", "chat_id": jid, "chat_type": "dm", "sender_id": jid, "person_id": "u_rec", "caller_name": "庚", "text": "排队第一条"}
            )
            ms.enqueue_inbox(
                {"wa_msg_id": "wait_3", "chat_id": jid, "chat_type": "dm", "sender_id": jid, "person_id": "u_rec", "caller_name": "庚", "text": "排队第二条"}
            )
            ob_id = ms.begin_outbox(jid, "崩溃前未确认", inbox_seq=s1)
            ms.close()

            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)
            ctrl = _FakeController(handler_fn=lambda g, c, t, cid: f"处理完成：{g}")
            with _BridgeFixture(db, waha, ctrl) as fx:
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))
                # Interrupted message MUST NOT rerun in controller
                self.assertEqual([c["goal"] for c in ctrl.calls], ["排队第一条", "排队第二条"])
                # First reply notifies interrupted in simple Chinese (no Latin letters)
                texts = [s["text"] for s in waha.sent]
                self.assertEqual(len(texts), 3)
                self.assertIn("中断", texts[0])
                self.assertIsNone(_LATIN_RE.search(texts[0]))
                self.assertEqual(texts[1], "处理完成：排队第一条")
                self.assertEqual(texts[2], "处理完成：排队第二条")

                # Stale 'sending' outbox row marked unconfirmed and NEVER resent
                outbox = {r["id"]: r for r in fx.messages.list_outbox()}
                self.assertEqual(outbox[ob_id]["status"], "unconfirmed")
                self.assertNotIn("崩溃前未确认", texts)

    def test_worker_survives_exception_and_always_answers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)

            def flaky_fn(goal: str, caller: str, chat_type: str, chat_id: str) -> str:
                if goal == "炸掉":
                    raise RuntimeError("boom_secret_tool_name")
                return "恢复正常了"

            ctrl = _FakeController(handler_fn=flaky_fn)
            with _BridgeFixture(db, waha, ctrl) as fx:
                jid = "601000000071@c.us"
                fx.people.add_person("u_err", "辛", "owner")
                fx.people.bind(jid, "u_err")

                with self.assertLogs("butler.waha_adapter", level="ERROR"):
                    _post_webhook(
                        fx.port,
                        {"event": "message", "payload": {"id": "e1", "from": jid, "fromMe": False, "body": "炸掉"}},
                        hmac_key="test-hmac-secret",
                    )
                    self.assertTrue(fx.server.wait_until_idle(timeout=5.0))

                _post_webhook(
                    fx.port,
                    {"event": "message", "payload": {"id": "e2", "from": jid, "fromMe": False, "body": "正常"}},
                    hmac_key="test-hmac-secret",
                )
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))

                self.assertEqual(len(waha.sent), 2)
                self.assertIsNone(_LATIN_RE.search(waha.sent[0]["text"]))
                self.assertNotIn("boom", waha.sent[0]["text"])
                self.assertEqual(waha.sent[1]["text"], "恢复正常了")

    def test_storage_failure_returns_500(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)
            ctrl = _FakeController()
            with _BridgeFixture(db, waha, ctrl) as fx:
                jid = "601000000072@c.us"
                fx.people.add_person("u_db", "壬", "owner")
                fx.people.bind(jid, "u_db")

                def _boom_enqueue(msg: dict[str, Any]) -> tuple[bool, int | None]:
                    raise RuntimeError("disk full")

                fx.messages.enqueue_inbox = _boom_enqueue  # type: ignore[method-assign]
                with self.assertLogs("butler.waha_adapter", level="ERROR"):
                    code, body = _post_webhook(
                        fx.port,
                        {"event": "message", "payload": {"id": "db_fail_1", "from": jid, "fromMe": False, "body": "测试"}},
                        hmac_key="test-hmac-secret",
                    )
                self.assertEqual(code, 500)
                self.assertIs(body.get("ok"), False)

    def test_outbox_states_sent_failed_unconfirmed_no_resend(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)
            ctrl = _FakeController(handler_fn=lambda g, c, t, cid: f"回复:{g}")
            jid = "601000000073@c.us"
            with _BridgeFixture(db, waha, ctrl, client_timeout=0.25) as fx:
                fx.people.add_person("u_out", "癸", "owner")
                fx.people.bind(jid, "u_out")

                # 1) sent
                waha.send_mode = "ok"
                _post_webhook(
                    fx.port,
                    {"event": "message", "payload": {"id": "ob_1", "from": jid, "fromMe": False, "body": "一"}},
                    hmac_key="test-hmac-secret",
                )
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))

                # 2) failed
                waha.send_mode = "fail"
                with self.assertLogs("butler.waha_adapter", level="WARNING"):
                    _post_webhook(
                        fx.port,
                        {"event": "message", "payload": {"id": "ob_2", "from": jid, "fromMe": False, "body": "二"}},
                        hmac_key="test-hmac-secret",
                    )
                    self.assertTrue(fx.server.wait_until_idle(timeout=5.0))

                # 3) unconfirmed (timeout)
                waha.send_mode = "timeout"
                waha.send_timeout_delay = 0.6
                with self.assertLogs("butler.waha_adapter", level="WARNING"):
                    _post_webhook(
                        fx.port,
                        {"event": "message", "payload": {"id": "ob_3", "from": jid, "fromMe": False, "body": "三"}},
                        hmac_key="test-hmac-secret",
                    )
                    self.assertTrue(fx.server.wait_until_idle(timeout=5.0))

                rows = fx.messages.list_outbox()
                self.assertEqual([r["status"] for r in rows], ["sent", "failed", "unconfirmed"])
                self.assertTrue(rows[0]["wa_msg_id"].startswith(f"true_{jid}_"))
                sent_before = len(waha.sent)

            # Restart with send_mode="ok": unconfirmed MUST NOT be resent
            waha.send_mode = "ok"
            with _BridgeFixture(db, waha, ctrl, client_timeout=0.5) as fx2:
                self.assertTrue(fx2.server.wait_until_idle(timeout=5.0))
                self.assertEqual(len(waha.sent), sent_before)


class TestFeature1AlwaysAnswerAndSecurity(unittest.TestCase):
    def test_voice_file_and_empty_reply_all_answer_simple_chinese(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)

            def handler(goal: str, caller: str, chat_type: str, chat_id: str) -> str:
                if goal == "空回复":
                    return "   "
                return f"已处理文字：{goal}"

            ctrl = _FakeController(handler_fn=handler)
            stt = _StubSTT(text="")
            with _BridgeFixture(db, waha, ctrl, stt=stt) as fx:
                jid = "601000000080@c.us"
                fx.people.add_person("u_ans", "测试成员", "owner")
                fx.people.bind(jid, "u_ans")

                # 1) Voice download fails -> HTTP 200 queued + simple Chinese reply (NOT 502)
                waha.media_fail = True
                with self.assertLogs("butler.waha_adapter", level="WARNING"):
                    code, _ = _post_webhook(
                        fx.port,
                        {
                            "event": "message",
                            "payload": {
                                "id": "v_dl_fail",
                                "from": jid,
                                "fromMe": False,
                                "type": "ptt",
                                "hasMedia": True,
                                "media": {"url": "/api/files/v1.ogg", "mimetype": "audio/ogg"},
                            },
                        },
                        hmac_key="test-hmac-secret",
                    )
                    self.assertEqual(code, 200)
                    self.assertTrue(fx.server.wait_until_idle(timeout=5.0))

                # 2) Voice transcribes to empty -> simple Chinese reply
                waha.media_fail = False
                code, _ = _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "v_empty",
                            "from": jid,
                            "fromMe": False,
                            "type": "ptt",
                            "hasMedia": True,
                            "media": {"url": "/api/files/v2.ogg", "mimetype": "audio/ogg"},
                        },
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertEqual(code, 200)
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))

                # 3) File/image WITHOUT text -> simple Chinese reply, controller NOT called
                _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "img_only",
                            "from": jid,
                            "fromMe": False,
                            "type": "image",
                            "hasMedia": True,
                            "body": "",
                            "media": {"url": "/api/files/p1.jpg", "mimetype": "image/jpeg"},
                        },
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))

                # 4) File/image WITH text -> handles text AND mentions file cannot be handled
                _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "doc_with_text",
                            "from": jid,
                            "fromMe": False,
                            "type": "document",
                            "hasMedia": True,
                            "body": "帮我记下这件事",
                            "media": {"url": "/api/files/a.pdf", "mimetype": "application/pdf"},
                        },
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))

                # 5) Empty/whitespace controller reply -> fallback simple Chinese reply
                _post_webhook(
                    fx.port,
                    {"event": "message", "payload": {"id": "empty_ctrl", "from": jid, "fromMe": False, "body": "空回复"}},
                    hmac_key="test-hmac-secret",
                )
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))

                self.assertEqual(len(waha.sent), 5)
                for sent in waha.sent:
                    txt = sent["text"]
                    self.assertTrue(txt.strip())
                    self.assertIsNone(_LATIN_RE.search(txt), f"Unexpected Latin text in reply: {txt!r}")

                self.assertIn("语音", waha.sent[0]["text"])
                self.assertIn("语音", waha.sent[1]["text"])
                self.assertIn("图片和文件", waha.sent[2]["text"])
                self.assertIn("已处理文字：帮我记下这件事", waha.sent[3]["text"])
                self.assertIn("图片和文件", waha.sent[3]["text"])
                self.assertEqual([c["goal"] for c in ctrl.calls], ["帮我记下这件事", "空回复"])

    def test_phone_number_inside_hidden_id_message_identifies_the_person(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)
            with _BridgeFixture(Path(td) / "butler.db", waha, _FakeController()) as fx:
                fx.people.add_person("u_alt", "测试成员", "family")
                fx.people.bind("601000000082@c.us", "u_alt")

                def send(msg_id: str, lid: str, phone: str, name: str, group: str = "") -> None:
                    key = {"participantAlt" if group else "remoteJidAlt": phone}
                    msg = {"id": msg_id, "from": group or lid, "fromMe": False, "body": "@管家 你好"}
                    if group:
                        msg["participant"] = lid
                    msg["_data"] = {"key": key, "pushName": name}
                    code, _ = _post_webhook(
                        fx.port, {"event": "message", "payload": msg}, hmac_key="test-hmac-secret"
                    )
                    self.assertEqual(code, 200)
                    self.assertTrue(fx.server.wait_until_idle(timeout=5.0))

                send("alt1", "111@lid", "601000000082@s.whatsapp.net", "某人")
                send("alt2", "111@lid", "601000000082@s.whatsapp.net", "某人", group="1200000002@g.us")
                self.assertEqual([m["chatId"] for m in waha.sent], ["111@lid", "1200000002@g.us"])
                send("alt3", "222@lid", "601999999999@s.whatsapp.net", "路人")
                self.assertEqual(len(waha.sent), 2)
                self.assertEqual(waha.lid_requests, [])
                unknown = str(fx.people.list_unknown())
                self.assertIn("601999999999@c.us", unknown)
                self.assertIn("路人", unknown)

    def test_unheard_group_voice_stays_silent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)
            with _BridgeFixture(Path(td) / "butler.db", waha, _FakeController(), stt=_StubSTT(text="")) as fx:
                jid = "601000000081@c.us"
                fx.people.add_person("u_grp", "测试成员", "family")
                fx.people.bind(jid, "u_grp")
                code, _ = _post_webhook(
                    fx.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "v_group",
                            "from": "1200000001@g.us",
                            "participant": jid,
                            "fromMe": False,
                            "type": "ptt",
                            "hasMedia": True,
                            "media": {"url": "/api/files/v.ogg", "mimetype": "audio/ogg"},
                        },
                    },
                    hmac_key="test-hmac-secret",
                )
                self.assertEqual(code, 200)
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))
                self.assertEqual(waha.sent, [])

    def test_voice_for_the_bot_is_kept_and_group_talk_is_not(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)
            kept = Path(td) / "voice"
            stt = _StubSTT(text="晚上吃什么")
            with _BridgeFixture(Path(td) / "butler.db", waha, _FakeController(), stt=stt, voice_folder=kept) as fx:
                jid = "601000000083@c.us"
                fx.people.add_person("u_keep", "测试成员", "family")
                fx.people.bind(jid, "u_keep")
                voice = {"participant": jid, "fromMe": False, "type": "ptt", "hasMedia": True}
                voice["media"] = {"url": "/api/files/v.ogg", "mimetype": "audio/ogg"}
                for msg_id, chat, count in (("k_group", "1200000001@g.us", 0), ("k_dm", jid, 1)):
                    event = {"event": "message", "payload": {"id": msg_id, "from": chat, **voice}}
                    _post_webhook(fx.port, event, hmac_key="test-hmac-secret")
                    self.assertTrue(fx.server.wait_until_idle(timeout=5.0))
                    self.assertEqual(len(list(kept.glob("*.ogg"))), count)
                note = json.loads(next(kept.glob("*.json")).read_text(encoding="utf-8"))
                self.assertEqual(note["text"], "晚上吃什么")

    def test_hmac_official_vector_and_reject_missing_or_wrong(self) -> None:
        # Official WAHA docs test vector
        official_body = b'{"event":"message","session":"default","engine":"WEBJS"}'
        official_sig = (
            "208f8a55dde9e05519e898b10b89bf0d0b3b0fdf11fdbf09b6b90476301b98d8"
            "097c462b2b17a6ce93b6b47a136cf2e78a33a63f6752c2c1631777076153fa89"
        )
        self.assertTrue(verify_webhook_hmac(official_body, official_sig, "my-secret-key"))
        self.assertFalse(verify_webhook_hmac(official_body, "0" * 128, "my-secret-key"))
        self.assertFalse(verify_webhook_hmac(official_body, "", "my-secret-key"))

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "butler.db"
            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)
            ctrl = _FakeController()
            with _BridgeFixture(db, waha, ctrl, hmac_key="my-hmac-key") as fx:
                jid = "601000000090@c.us"
                fx.people.add_person("u_hmac", "验证员", "owner")
                fx.people.bind(jid, "u_hmac")
                payload = {"event": "message", "payload": {"id": "h1", "from": jid, "fromMe": False, "body": "签名测试"}}

                code_missing, _ = _post_webhook(fx.port, payload, hmac_key=None)
                self.assertEqual(code_missing, 401)
                code_wrong, _ = _post_webhook(fx.port, payload, signature_override="deadbeef")
                self.assertEqual(code_wrong, 401)
                self.assertEqual(fx.messages.list_inbox(), [])

                code_ok, body_ok = _post_webhook(fx.port, payload, hmac_key="my-hmac-key")
                self.assertEqual(code_ok, 200)
                self.assertTrue(body_ok.get("queued"))
                self.assertTrue(fx.server.wait_until_idle(timeout=5.0))
                self.assertEqual(len(waha.sent), 1)

    def test_waha_client_start_session_enables_noweb_store(self) -> None:
        waha = _FakeWahaHttpServer()
        self.addCleanup(waha.close)
        client = WahaClient(base_url=waha.base_url, api_key="k", session="default")
        client.start_session()
        self.assertEqual(
            waha.start_session_bodies[0],
            {"name": "default", "config": {"noweb": {"store": {"enabled": True, "fullSync": False}}}},
        )


class TestFeature1AppAndConfig(unittest.TestCase):
    def test_app_refuses_without_hmac_or_without_people(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            env_file = Path(td) / "dummy.env"
            env_file.write_text("", encoding="utf-8")

            # Missing HMAC key
            s_no_hmac = app.load_app_settings(
                env={"BUTLER_DATA_DIR": str(data_dir), "BUTLER_WEBHOOK_PORT": "0"},
                env_file=env_file,
            )
            with self.assertRaises(RuntimeError) as ctx:
                app.build_app_runtime(s_no_hmac)
            self.assertIn("WHATSAPP_HOOK_HMAC_KEY", str(ctx.exception))

            # Has HMAC key, zero people
            s_no_people = app.load_app_settings(
                env={
                    "BUTLER_DATA_DIR": str(data_dir),
                    "BUTLER_WEBHOOK_PORT": "0",
                    "WHATSAPP_HOOK_HMAC_KEY": "abc",
                },
                env_file=env_file,
            )
            with self.assertRaises(RuntimeError) as ctx2:
                app.build_app_runtime(s_no_people)
            self.assertIn("还没有任何成员", str(ctx2.exception))

    def test_app_env_fallback_and_clean_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            env_file = Path(td) / "dummy.env"
            env_file.write_text(
                "WHATSAPP_HOOK_HMAC_KEY=from-env-file\n"
                "WAHA_API_KEY_PLAIN=from-env-file-key\n",
                encoding="utf-8",
            )
            settings = app.load_app_settings(
                env={"BUTLER_DATA_DIR": str(data_dir), "BUTLER_WEBHOOK_PORT": "0"},
                env_file=env_file,
            )
            self.assertEqual(settings.webhook_hmac_key, "from-env-file")
            self.assertEqual(settings.waha_api_key, "from-env-file-key")
            self.assertEqual(settings.db_path, data_dir / "butler.db")

            # Populate one person so app starts
            ps = PeopleStore(settings.db_path)
            ps.add_person("u_app", "启动测试", "owner")
            ps.bind("601000000095@c.us", "u_app")
            ps.close()

            waha = _FakeWahaHttpServer()
            self.addCleanup(waha.close)
            stop_ev = threading.Event()
            rc_holder: list[int] = []
            out = io.StringIO()

            def _runner() -> None:
                with redirect_stdout(out):
                    rc_holder.append(
                        app.run_app(
                            settings,
                            waha_client=WahaClient(base_url=waha.base_url),
                            controller=_FakeController(),
                            stt=_StubSTT(),
                            stop_event=stop_ev,
                        )
                    )

            th = threading.Thread(target=_runner)
            th.start()
            time.sleep(0.25)
            stop_ev.set()
            th.join(timeout=5.0)
            self.assertFalse(th.is_alive())
            self.assertEqual(rc_holder, [0])

    def test_app_subprocess_stops_on_terminate(self) -> None:
        # In a Windows venv python.exe starts the real one, which lets go of the database a moment later.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            data_dir = Path(td) / "data"
            ps = PeopleStore(data_dir / "butler.db")
            ps.add_person("u_sig", "信号测试", "owner")
            ps.close()

            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            env["BUTLER_DATA_DIR"] = str(data_dir)
            env["WHATSAPP_HOOK_HMAC_KEY"] = "subprocess-test-key"
            env["BUTLER_WEBHOOK_PORT"] = "0"
            env["BUTLER_WEBHOOK_HOST"] = "127.0.0.1"
            env["OLLAMA_BASE_URL"] = "http://127.0.0.1:1"  # a test must not load the real models
            env["BUTLER_WHISPER_MODEL"] = "not-installed"

            proc = subprocess.Popen(
                [sys.executable, "-m", "butler.app"],
                cwd=str(_REPO_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            try:
                assert proc.stdout is not None
                first_line = proc.stdout.readline()
                self.assertIn("Butler 已启动", first_line)
                if os.name == "nt":
                    proc.terminate()
                else:
                    proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=5.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

    def test_compose_env_example_and_gitignore(self) -> None:
        compose = (_REPO_ROOT / "waha" / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("session.status", compose)
        self.assertIn("WHATSAPP_HOOK_HMAC_KEY", compose)
        self.assertIn("WAHA_IMAGE_TAG:-latest-2026.11.1", compose)

        env_ex = (_REPO_ROOT / "waha" / ".env.example").read_text(encoding="utf-8")
        self.assertIn("WHATSAPP_HOOK_HMAC_KEY=", env_ex)
        self.assertIn("WAHA_IMAGE_TAG=", env_ex)

        gitignore = (_REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("data/", gitignore)


if __name__ == "__main__":
    unittest.main()
