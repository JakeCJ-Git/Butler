"""Tests for Feature 8: family files over WhatsApp (checking, scanning, OCR, vault, WAHA)."""

from __future__ import annotations

import base64
import builtins
import hashlib
import hmac
import io
import json
import logging
import re
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from butler import app
from butler.backend import LiveBackend
from butler.controller import RunTrace
from butler.files import (
    DEFAULT_MAX_FILE_BYTES,
    ClamdScanner,
    DefenderScanner,
    DisabledScanner,
    RapidOcrEngine,
    ScanResult,
    build_scanner_from_settings,
    check_incoming_file,
    compute_sha256,
    detect_expiry_dates,
    detect_file_type,
    detect_identity_document,
    extract_content,
    spoken_date_zh,
)
from butler.history_store import ChatHistoryStore
from butler.identity import PeopleStore, PersonRegistry
from butler.message_store import MessageStore
from butler.permissions import PermissionStore
from butler.reminders import TZ_PLUS8
from butler.vault import STAGED_TTL_SECONDS, VaultService, VaultStore, register_vault_tools
from butler.waha_adapter import WahaClient, WahaTimeoutError, create_waha_server

_LATIN_RE = re.compile(r"[A-Za-z]")


def _make_eicar_bytes() -> bytes:
    """Assemble the harmless EICAR test string from parts so AV does not flag this source file."""
    parts = [
        b"X5O!P%@AP",
        b"[4\\PZX54(P^)",
        b"7CC)7}$",
        b"EICAR-STANDARD-",
        b"ANTIVIRUS-TEST-",
        b"FILE!$H+H*",
    ]
    return b"".join(parts)


def _make_pdf_bytes(text: str = "", *, password: str | None = None, algorithm: str = "AES-256") -> bytes:
    """Generate a real PDF with reportlab (for text rendering) or pypdf."""
    from pypdf import PdfReader, PdfWriter

    if text:
        from reportlab.pdfgen import canvas

        buf = io.BytesIO()
        c = canvas.Canvas(buf)
        y = 780
        for line in text.splitlines():
            c.drawString(50, y, line)
            y -= 20
        c.save()
        raw = buf.getvalue()
        if password is None:
            return raw
        reader = PdfReader(io.BytesIO(raw))
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
    else:
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)

    if password is not None:
        writer.encrypt(user_password=password, algorithm=algorithm)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _make_image_bytes(fmt: str = "PNG", text: str = "") -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (480, 140), color=(255, 255, 255))
    if text:
        draw = ImageDraw.Draw(img)
        draw.text((20, 40), text, fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _make_scanned_pdf_bytes(image_png_bytes: bytes) -> bytes:
    """Build a PDF whose single page contains only an embedded PNG image (no text layer)."""
    from PIL import Image
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    with Image.open(io.BytesIO(image_png_bytes)) as img:
        w, h = img.size
        c = canvas.Canvas(buf, pagesize=(w, h))
        c.drawImage(ImageReader(io.BytesIO(image_png_bytes)), 0, 0, width=w, height=h)
        c.save()
    return buf.getvalue()


def _sign(raw_body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()


def _post_webhook(port: int, payload: dict[str, Any], hmac_key: str = "test-hmac-secret") -> tuple[int, dict[str, Any]]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Webhook-Hmac": _sign(raw, hmac_key),
    }
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/waha/webhook",
        data=raw,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class _FakeScanner:
    def __init__(self, *, mode: str = "clean", detail: str = "ok") -> None:
        self.mode = mode  # "clean" | "infected" | "error" | "eicar"
        self.detail = detail
        self.calls = 0

    def scan(self, data: bytes) -> ScanResult:
        self.calls += 1
        if self.mode == "error":
            return ScanResult(status="error", detail=self.detail, engine="fake")
        if self.mode == "infected":
            return ScanResult(status="infected", detail=self.detail, engine="fake")
        if self.mode == "eicar" and _make_eicar_bytes() in data:
            return ScanResult(status="infected", detail="EICAR-Test-File FOUND", engine="fake")
        return ScanResult(status="clean", detail="OK", engine="fake")


class _StubOcr:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.calls = 0

    def recognize_image_bytes(self, image_bytes: bytes) -> str:
        self.calls += 1
        return self.text


class _FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 22, 10, 0, 0, tzinfo=TZ_PLUS8)

    def now(self) -> datetime:
        return self.current

    def advance(self, **kwargs: Any) -> None:
        self.current = self.current + timedelta(**kwargs)


class _FakeClamdServer:
    """Minimal TCP server implementing ClamAV zINSTREAM\\0 framing for tests."""

    def __init__(self) -> None:
        self.eicar = _make_eicar_bytes()
        self.force_response: str | None = None
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self.received_streams: list[bytes] = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _recv_exact(self, conn: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            part = conn.recv(n - len(buf))
            if not part:
                break
            buf.extend(part)
        return bytes(buf)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(2.0)
                cmd = bytearray()
                while True:
                    b = conn.recv(1)
                    if not b or b == b"\x00":
                        break
                    cmd.extend(b)
                if bytes(cmd) != b"zINSTREAM":
                    conn.sendall(b"UNKNOWN COMMAND\x00")
                    continue
                payload = bytearray()
                while True:
                    hdr = self._recv_exact(conn, 4)
                    if len(hdr) < 4:
                        break
                    size = struct.unpack("!I", hdr)[0]
                    if size == 0:
                        break
                    payload.extend(self._recv_exact(conn, size))
                data = bytes(payload)
                self.received_streams.append(data)
                if self.force_response is not None:
                    conn.sendall(self.force_response.encode("utf-8") + b"\x00")
                elif self.eicar in data:
                    conn.sendall(b"stream: Eicar-Test-Signature FOUND\x00")
                else:
                    conn.sendall(b"stream: OK\x00")

    def close(self) -> None:
        self._stop.set()
        self.thread.join(timeout=3.0)
        self.sock.close()


class _FakeWahaFileServer:
    """Fake WAHA HTTP server supporting sendText, sendFile, and /api/files downloads."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sent_texts: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.downloads: list[str] = []
        self.media_map: dict[str, tuple[bytes, str]] = {}
        self.send_file_mode: str = "ok"  # "ok" | "no_id" | "fail" | "timeout"
        self.timeout_delay: float = 0.6
        self.msg_counter = 0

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
                path = urllib.parse.urlparse(self.path).path
                if path.startswith("/api/files/"):
                    with parent.lock:
                        parent.downloads.append(path)
                        item = parent.media_map.get(path)
                    if item is None:
                        self._write_json(404, {"error": "not found"})
                        return
                    data, mime = item
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self._write_json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/api/sendText":
                    with parent.lock:
                        parent.msg_counter += 1
                        mid = f"txt_{parent.msg_counter}"
                        parent.sent_texts.append({"chatId": body.get("chatId"), "text": body.get("text"), "id": mid})
                    self._write_json(200, {"id": mid})
                    return
                if self.path == "/api/sendFile":
                    with parent.lock:
                        mode = parent.send_file_mode
                        delay = parent.timeout_delay
                        parent.msg_counter += 1
                        mid = f"file_{parent.msg_counter}"
                        file_obj = body.get("file") or {}
                        raw_bytes = base64.b64decode(file_obj.get("data") or "")
                        parent.sent_files.append(
                            {
                                "chatId": body.get("chatId"),
                                "filename": file_obj.get("filename"),
                                "mimetype": file_obj.get("mimetype"),
                                "caption": body.get("caption"),
                                "data": raw_bytes,
                                "id": mid,
                            }
                        )
                    if mode == "timeout":
                        time.sleep(delay)
                        try:
                            self._write_json(200, {"id": mid})
                        except OSError:
                            pass
                        return
                    if mode == "fail":
                        self._write_json(500, {"error": "sendFile failed"})
                        return
                    if mode == "no_id":
                        self._write_json(200, {"ok": True})
                        return
                    self._write_json(200, {"id": mid})
                    return
                self._write_json(404, {"error": "not found"})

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


class _ScriptedVaultController:
    """Deterministic fake controller executing vault tool calls without any real LLM."""

    def __init__(self, sandbox: LiveBackend, handler: Any) -> None:
        self.sandbox = sandbox
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def run(
        self,
        goal: str,
        *,
        now_str: str | None = None,
        caller: str | None = None,
        chat_type: str | None = None,
    ) -> RunTrace:
        staged = self.sandbox.visible_staged_uploads()
        self.calls.append(
            {
                "goal": goal,
                "caller": caller,
                "chat_type": chat_type,
                "staged": staged,
            }
        )
        reply = self.handler(goal, caller, chat_type, staged, self.sandbox)
        return RunTrace(mode="native", goal=goal, status="final_answer", final_output=reply)


class _BridgeEnv:
    def __init__(
        self,
        data_dir: Path,
        fake_waha: _FakeWahaFileServer,
        *,
        clock: _FakeClock | None = None,
        scanner: Any = None,
        ocr: Any = None,
        ctrl_handler: Any = None,
        client_timeout: float = 5.0,
        seed_people: bool = False,
    ) -> None:
        self.data_dir = data_dir
        self.db_path = data_dir / "butler.db"
        self.clock = clock or _FakeClock()
        self.people = PeopleStore(self.db_path)
        if seed_people:
            self.people.add_person("p_owner", "房主甲", "owner", default_room="书房")
            self.people.bind("601000000001@c.us", "p_owner")
            self.people.add_person("p_family", "家人乙", "family", default_room="客厅")
            self.people.bind("601000000002@c.us", "p_family")
            self.people.add_person("p_guard", "保安丙", "security")
            self.people.bind("601000000003@c.us", "p_guard")
            self.people.add_person("p_other", "家人丁", "family", default_room="次卧")
            self.people.bind("601000000004@c.us", "p_other")
        self.registry = PersonRegistry(people_store=self.people, sqlite_path=self.db_path)
        self.history = ChatHistoryStore(db_path=self.db_path)
        self.messages = MessageStore(db_path=self.db_path)
        self.permissions = PermissionStore(db_path=self.db_path)
        self.vault_store = VaultStore(
            db_path=self.db_path,
            vault_dir=data_dir / "vault",
            staging_dir=data_dir / "vault_staged",
            now_fn=self.clock.now,
        )
        self.client = WahaClient(
            base_url=fake_waha.base_url,
            api_key="fake-key",
            session="default",
            timeout=client_timeout,
        )
        self.backend = LiveBackend(
            person_registry=self.registry,
            history_store=self.history,
            permission_store=self.permissions,
        )
        self.vault_service = VaultService(
            store=self.vault_store,
            backend=self.backend,
            waha_client=self.client,
            message_store=self.messages,
            person_registry=self.registry,
            scanner=scanner if scanner is not None else _FakeScanner(mode="eicar"),
            ocr_engine=ocr if ocr is not None else _StubOcr(),
        )
        register_vault_tools(self.backend, self.vault_service)
        default_handler = lambda g, c, ct, st, sb: f"已收到文字：{g}"
        self.ctrl = _ScriptedVaultController(self.backend, ctrl_handler or default_handler)
        self.server = create_waha_server(
            host="127.0.0.1",
            port=0,
            waha_client=self.client,
            controller=self.ctrl,
            person_registry=self.registry,
            history_store=self.history,
            people_store=self.people,
            message_store=self.messages,
            webhook_hmac_key="test-hmac-secret",
            require_hmac=True,
            vault_service=self.vault_service,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self._closed = False

    def __enter__(self) -> _BridgeEnv:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.server.shutdown()
        self.thread.join(timeout=5.0)
        self.server.server_close()
        for store in (
            self.vault_store,
            self.permissions,
            self.messages,
            self.history,
            self.registry,
            self.people,
        ):
            store.close()


class TestFileCheckingAndScanners(unittest.TestCase):
    def test_detect_file_type_uses_magic_bytes_only(self) -> None:
        self.assertEqual(detect_file_type(_make_pdf_bytes()).kind, "pdf")
        self.assertEqual(detect_file_type(_make_image_bytes("JPEG")).kind, "jpeg")
        self.assertEqual(detect_file_type(_make_image_bytes("PNG")).kind, "png")
        self.assertEqual(detect_file_type(_make_image_bytes("WEBP")).kind, "webp")
        self.assertIsNone(detect_file_type(b"not a pdf even if named a.pdf"))
        self.assertIsNone(detect_file_type(b""))

    def test_size_limit_and_unconfigured_scanner(self) -> None:
        pdf = _make_pdf_bytes("hello")
        res_unconf = check_incoming_file(pdf, scanner=None)
        self.assertFalse(res_unconf.ok)
        self.assertEqual(res_unconf.reason, "scanner_unconfigured")
        self.assertIsNone(_LATIN_RE.search(res_unconf.user_message))

        res_big = check_incoming_file(pdf, scanner=_FakeScanner(), max_bytes=16)
        self.assertFalse(res_big.ok)
        self.assertEqual(res_big.reason, "too_large")
        self.assertIsNone(_LATIN_RE.search(res_big.user_message))

        self.assertEqual(DEFAULT_MAX_FILE_BYTES, 25 * 1024 * 1024)
        self.assertIsNone(build_scanner_from_settings(""))
        self.assertIsInstance(build_scanner_from_settings("off"), DisabledScanner)
        self.assertIsInstance(build_scanner_from_settings("clamd"), ClamdScanner)
        self.assertIsInstance(build_scanner_from_settings("defender"), DefenderScanner)
        with self.assertRaises(ValueError):
            build_scanner_from_settings("invalid")

    def test_clamd_instream_clean_infected_and_error(self) -> None:
        srv = _FakeClamdServer()
        self.addCleanup(srv.close)
        scanner = ClamdScanner(host="127.0.0.1", port=srv.port, timeout=3.0)

        pdf = _make_pdf_bytes("clean file")
        self.assertEqual(scanner.scan(pdf).status, "clean")
        self.assertEqual(srv.received_streams[-1], pdf)

        eicar = _make_eicar_bytes()
        inf_res = scanner.scan(eicar)
        self.assertEqual(inf_res.status, "infected")

        chk_inf = check_incoming_file(eicar, scanner=scanner)
        self.assertFalse(chk_inf.ok)
        self.assertEqual(chk_inf.reason, "virus_found")
        self.assertIn("病毒", chk_inf.user_message)

        srv.force_response = "INSTREAM size limit exceeded. ERROR"
        err_res = scanner.scan(pdf)
        self.assertEqual(err_res.status, "error")

        chk_err = check_incoming_file(pdf, scanner=scanner)
        self.assertFalse(chk_err.ok)
        self.assertEqual(chk_err.reason, "scan_failed")
        self.assertIn("不是发现了病毒", chk_err.user_message)

        # Unreachable port -> error (treated as scan failure, never clean)
        dead_port_scanner = ClamdScanner(host="127.0.0.1", port=1, timeout=1.0)
        self.assertEqual(dead_port_scanner.scan(pdf).status, "error")

    def test_defender_scanner_exit_codes_and_missing_exe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_exe = Path(td) / "MpCmdRun.exe"
            fake_exe.write_bytes(b"stub")
            scanner = DefenderScanner(exe_path=fake_exe)

            with patch("butler.files.subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess([], 0, stdout="found no threats", stderr="")
                self.assertEqual(scanner.scan(b"abc").status, "clean")
                called_args = mock_run.call_args[0][0]
                self.assertIn("-ScanType", called_args)
                self.assertIn("3", called_args)
                self.assertIn("-DisableRemediation", called_args)

                mock_run.return_value = subprocess.CompletedProcess([], 2, stdout="EICAR found", stderr="")
                self.assertEqual(scanner.scan(_make_eicar_bytes()).status, "infected")

                mock_run.return_value = subprocess.CompletedProcess([], 1, stdout="", stderr="engine error")
                self.assertEqual(scanner.scan(b"abc").status, "error")

        missing_scanner = DefenderScanner(exe_path=Path(td) / "nonexistent_MpCmdRun.exe")
        self.assertEqual(missing_scanner.scan(b"abc").status, "error")

    def test_eicar_inside_pdf_and_fake_pdf_rejected(self) -> None:
        eicar_pdf = _make_pdf_bytes("test") + b"\n" + _make_eicar_bytes()
        out = check_incoming_file(eicar_pdf, scanner=_FakeScanner(mode="eicar"))
        self.assertFalse(out.ok)
        self.assertEqual(out.reason, "virus_found")

        fake_pdf = b"hello world this is plain text"
        out2 = check_incoming_file(fake_pdf, scanner=_FakeScanner(mode="eicar"))
        self.assertFalse(out2.ok)
        self.assertEqual(out2.reason, "unsupported_type")


class TestContentReadingAndHelpers(unittest.TestCase):
    def test_pdf_text_expiry_and_identity_detection(self) -> None:
        pdf = _make_pdf_bytes("House Insurance Policy\nValid until 2027-06-30\nTarikh luput: 30 Jun 2027")
        ft = detect_file_type(pdf)
        assert ft is not None
        res = extract_content(pdf, ft)
        self.assertFalse(res.locked_pdf)
        self.assertIn("House Insurance", res.text)
        self.assertIn("2027-06-30", res.expiry_dates)
        self.assertEqual(spoken_date_zh("2027-06-30"), "2027年6月30日（周三）")

        self.assertEqual(detect_expiry_dates("有效期至 2028年1月5日"), ("2028-01-05",))
        self.assertEqual(detect_expiry_dates("Tamat tempoh: 15/08/2027"), ("2027-08-15",))
        is_id, label = detect_identity_document(filename="my_passport.pdf")
        self.assertTrue(is_id)
        self.assertEqual(label, "护照")
        is_id2, label2 = detect_identity_document(text="KAD PENGENALAN MyKad")
        self.assertTrue(is_id2)
        self.assertEqual(label2, "身份证")

    def test_aes_pdf_unlock_and_wrong_password(self) -> None:
        pdf = _make_pdf_bytes("Secret House Contract 2026", password="open-sesame-99", algorithm="AES-256")
        ft = detect_file_type(pdf)
        assert ft is not None
        r_locked = extract_content(pdf, ft)
        self.assertTrue(r_locked.locked_pdf)
        self.assertFalse(r_locked.wrong_password)

        r_wrong = extract_content(pdf, ft, password="wrong-password")
        self.assertTrue(r_wrong.locked_pdf)
        self.assertTrue(r_wrong.wrong_password)

        r_ok = extract_content(pdf, ft, password="open-sesame-99")
        self.assertFalse(r_ok.locked_pdf)
        self.assertIn("Secret House Contract", r_ok.text)

    def test_scanned_pdf_and_images_use_ocr(self) -> None:
        png = _make_image_bytes("PNG", text="HELLO")
        scanned = _make_scanned_pdf_bytes(png)
        ft_pdf = detect_file_type(scanned)
        ft_png = detect_file_type(png)
        ft_webp = detect_file_type(_make_image_bytes("WEBP", text="HI"))
        assert ft_pdf is not None and ft_png is not None and ft_webp is not None

        ocr = _StubOcr(text="房屋保险单 有效期至 2027-09-01")
        r_scan = extract_content(scanned, ft_pdf, ocr_engine=ocr)
        self.assertTrue(r_scan.ocr_used)
        self.assertIn("房屋保险单", r_scan.text)
        self.assertEqual(r_scan.expiry_dates, ("2027-09-01",))

        r_img = extract_content(png, ft_png, ocr_engine=ocr)
        self.assertTrue(r_img.ocr_used)
        self.assertEqual(ocr.calls, 2)

    def test_lazy_imports_missing_gracefully(self) -> None:
        real_import = builtins.__import__

        def _block_optional(name: str, *args: Any, **kwargs: Any) -> Any:
            if name in ("pypdf", "rapidocr_onnxruntime"):
                raise ImportError(f"blocked {name}")
            return real_import(name, *args, **kwargs)

        pdf = _make_pdf_bytes("hello")
        ft_pdf = detect_file_type(pdf)
        assert ft_pdf is not None
        with patch("builtins.__import__", side_effect=_block_optional):
            res = extract_content(pdf, ft_pdf, filename="passport.pdf")
            self.assertIn("pypdf_missing", res.warnings)
            self.assertTrue(res.is_identity_doc)
            ocr = RapidOcrEngine()
            self.assertEqual(ocr.recognize_image_bytes(_make_image_bytes("PNG")), "")


class TestEndToEndVaultAndWahaBridge(unittest.TestCase):
    def test_receive_with_words_and_without_words_and_restart(self) -> None:
        waha = _FakeWahaFileServer()
        self.addCleanup(waha.close)
        clock = _FakeClock()
        pdf_bytes = _make_pdf_bytes("House Insurance Policy 2026\nValid until 2027-05-20")
        png_bytes = _make_image_bytes("PNG", text="CAR")
        waha.media_map["/api/files/default/house.pdf"] = (pdf_bytes, "application/pdf")
        waha.media_map["/api/files/default/car.png"] = (png_bytes, "image/png")

        def _save_handler(goal: str, caller: str, chat_type: str, staged: list[dict[str, Any]], sb: LiveBackend) -> str:
            if staged:
                res = sb.execute("vault_save", {"staging_id": staged[0]["staging_id"], "title": goal})
                return f"存好了：{res.get('title')}" if res.get("ok") else res.get("error", "")
            return f"文字：{goal}"

        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            with _BridgeEnv(
                data_dir,
                waha,
                clock=clock,
                ocr=_StubOcr("Insurans kereta car policy"),
                ctrl_handler=_save_handler,
                seed_people=True,
            ) as env:
                # 1) Sent WITH words -> goes straight to controller with visible staged upload
                _post_webhook(
                    env.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "m_pdf_cap",
                            "from": "601000000001@c.us",
                            "fromMe": False,
                            "type": "document",
                            "hasMedia": True,
                            "body": "帮我存下来，叫房屋保险",
                            "media": {"url": "http://unreachable:9/api/files/default/house.pdf", "mimetype": "application/pdf", "filename": "house.pdf"},
                        },
                    },
                )
                self.assertTrue(env.server.wait_until_idle(timeout=5.0))
                self.assertEqual(len(env.ctrl.calls), 1)
                self.assertTrue(env.ctrl.calls[0]["staged"])
                self.assertIn("存好了", waha.sent_texts[-1]["text"])
                # Expiry date offered as a question, never auto-saved as a reminder/fact
                self.assertIn("2027年5月20日", waha.sent_texts[-1]["text"])
                # Stored file uses program-generated name, not original filename
                vault_files = list((data_dir / "vault").iterdir())
                self.assertEqual(len(vault_files), 1)
                self.assertNotEqual(vault_files[0].name, "house.pdf")
                self.assertEqual(vault_files[0].read_bytes(), pdf_bytes)

                # 2) Sent WITHOUT words -> asks whether to keep & name; does NOT call controller
                _post_webhook(
                    env.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "m_img_nocap",
                            "from": "601000000001@c.us",
                            "fromMe": False,
                            "type": "image",
                            "hasMedia": True,
                            "body": "",
                            "media": {"url": "/api/files/default/car.png", "mimetype": "image/png", "filename": "car.png"},
                        },
                    },
                )
                self.assertTrue(env.server.wait_until_idle(timeout=5.0))
                self.assertEqual(len(env.ctrl.calls), 1)
                self.assertIn("要不要帮您存下来", waha.sent_texts[-1]["text"])

                # Second person CANNOT see owner's staged upload
                env.backend.caller = "家人乙"
                self.assertEqual(env.backend.visible_staged_uploads(), [])
                env.backend.caller = "房主甲"
                self.assertEqual(len(env.backend.visible_staged_uploads()), 1)

            # 3) RESTART between receiving and keeping
            with _BridgeEnv(
                data_dir,
                waha,
                clock=clock,
                ocr=_StubOcr("Insurans kereta car policy"),
                ctrl_handler=_save_handler,
                seed_people=False,
            ) as env2:
                env2.backend.caller = "房主甲"
                self.assertEqual(len(env2.backend.visible_staged_uploads()), 1)
                _post_webhook(
                    env2.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "m_name_after_restart",
                            "from": "601000000001@c.us",
                            "fromMe": False,
                            "body": "汽车保单",
                        },
                    },
                )
                self.assertTrue(env2.server.wait_until_idle(timeout=5.0))
                self.assertEqual(len(env2.ctrl.calls), 1)
                self.assertIn("存好了：汽车保单", waha.sent_texts[-1]["text"])
                # OCR text is searchable in Malay & English
                env2.backend.caller = "房主甲"
                found = env2.backend.execute("vault_find", {"query": "kereta insurans"})
                self.assertTrue(found["ok"])
                self.assertEqual(found["documents"][0]["title"], "汽车保单")

    def test_unknown_security_and_group_mention_rules(self) -> None:
        waha = _FakeWahaFileServer()
        self.addCleanup(waha.close)
        waha.media_map["/api/files/default/a.pdf"] = (_make_pdf_bytes("hello"), "application/pdf")

        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            with _BridgeEnv(data_dir, waha, seed_people=True) as env:
                # Unknown sender -> nothing downloaded or stored
                _post_webhook(
                    env.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "u1",
                            "from": "601999999999@c.us",
                            "fromMe": False,
                            "type": "document",
                            "hasMedia": True,
                            "body": "save this",
                            "media": {"url": "/api/files/default/a.pdf", "mimetype": "application/pdf"},
                        },
                    },
                )
                # Security sender -> nothing downloaded or stored
                _post_webhook(
                    env.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "s1",
                            "from": "601000000003@c.us",
                            "fromMe": False,
                            "type": "document",
                            "hasMedia": True,
                            "body": "save this",
                            "media": {"url": "/api/files/default/a.pdf", "mimetype": "application/pdf"},
                        },
                    },
                )
                # Group WITHOUT mention -> ignored, nothing downloaded
                _post_webhook(
                    env.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "g1",
                            "from": "1200000001@g.us",
                            "participant": "601000000001@c.us",
                            "fromMe": False,
                            "type": "document",
                            "hasMedia": True,
                            "body": "这是今天的单子",
                            "media": {"url": "/api/files/default/a.pdf", "mimetype": "application/pdf"},
                        },
                    },
                )
                self.assertTrue(env.server.wait_until_idle(timeout=5.0))
                self.assertEqual(waha.downloads, [])
                self.assertEqual(list((data_dir / "vault_staged").iterdir()), [])

                # Group WITH mention only -> accepted and asked for name
                _post_webhook(
                    env.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "g2",
                            "from": "1200000001@g.us",
                            "participant": "601000000001@c.us",
                            "fromMe": False,
                            "type": "document",
                            "hasMedia": True,
                            "body": "@管家",
                            "media": {"url": "/api/files/default/a.pdf", "mimetype": "application/pdf"},
                        },
                    },
                )
                self.assertTrue(env.server.wait_until_idle(timeout=5.0))
                self.assertEqual(len(waha.downloads), 1)
                self.assertIn("要不要帮您存下来", waha.sent_texts[-1]["text"])

    def test_staged_expires_after_24_hours(self) -> None:
        waha = _FakeWahaFileServer()
        self.addCleanup(waha.close)
        clock = _FakeClock()
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            with _BridgeEnv(data_dir, waha, clock=clock, seed_people=True) as env:
                res = env.vault_service.stage_incoming_file(
                    data=_make_pdf_bytes("temp doc"),
                    owner_person_id="p_owner",
                    owner_name="房主甲",
                    chat_id="601000000001@c.us",
                    chat_type="dm",
                    original_filename="temp.pdf",
                )
                self.assertTrue(res.ok)
                self.assertEqual(len(list((data_dir / "vault_staged").iterdir())), 1)

                clock.advance(seconds=STAGED_TTL_SECONDS + 1)
                env.backend.caller = "房主甲"
                self.assertEqual(env.backend.visible_staged_uploads(), [])
                self.assertEqual(list((data_dir / "vault_staged").iterdir()), [])
                save_res = env.backend.execute("vault_save", {"staging_id": res.staging_id, "title": "expired"})
                self.assertFalse(save_res["ok"])
                self.assertEqual(save_res["status"], "not_found")

    def test_locked_pdf_password_masked_and_never_logged_or_stored(self) -> None:
        waha = _FakeWahaFileServer()
        self.addCleanup(waha.close)
        secret_pw = "MyS3cr3tPass!"
        wrong_pw = "BadPass999"
        locked_pdf = _make_pdf_bytes("Confidential Medical Report", password=secret_pw, algorithm="AES-256")
        waha.media_map["/api/files/default/med.pdf"] = (locked_pdf, "application/pdf")

        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            with _BridgeEnv(data_dir, waha, seed_people=True) as env:
                log_records: list[str] = []

                class _CaptureHandler(logging.Handler):
                    def emit(self, record: logging.LogRecord) -> None:
                        log_records.append(record.getMessage())

                cap = _CaptureHandler()
                logging.getLogger().addHandler(cap)
                self.addCleanup(logging.getLogger().removeHandler, cap)

                _post_webhook(
                    env.port,
                    {
                        "event": "message",
                        "payload": {
                            "id": "lk1",
                            "from": "601000000001@c.us",
                            "fromMe": False,
                            "type": "document",
                            "hasMedia": True,
                            "body": "",
                            "media": {"url": "/api/files/default/med.pdf", "mimetype": "application/pdf", "filename": "med.pdf"},
                        },
                    },
                )
                self.assertTrue(env.server.wait_until_idle(timeout=5.0))
                self.assertIn("密码", waha.sent_texts[-1]["text"])

                # Wrong password
                _post_webhook(
                    env.port,
                    {
                        "event": "message",
                        "payload": {"id": "lk2", "from": "601000000001@c.us", "fromMe": False, "body": wrong_pw},
                    },
                )
                self.assertTrue(env.server.wait_until_idle(timeout=5.0))
                self.assertIn("密码不对", waha.sent_texts[-1]["text"])

                # Right password
                _post_webhook(
                    env.port,
                    {
                        "event": "message",
                        "payload": {"id": "lk3", "from": "601000000001@c.us", "fromMe": False, "body": secret_pw},
                    },
                )
                self.assertTrue(env.server.wait_until_idle(timeout=5.0))
                self.assertIn("解锁并读出文字", waha.sent_texts[-1]["text"])

                # Check neither password appears in inbox_messages, chat_messages, staged_uploads, or logs
                inbox_dump = json.dumps(env.messages.list_inbox(), ensure_ascii=False)
                self.assertNotIn(wrong_pw, inbox_dump)
                self.assertNotIn(secret_pw, inbox_dump)
                self.assertIn("已隐藏密码", inbox_dump)

                hist = env.history.search(chat_id="601000000001@c.us", limit=10)
                hist_dump = json.dumps(hist, ensure_ascii=False)
                self.assertNotIn(wrong_pw, hist_dump)
                self.assertNotIn(secret_pw, hist_dump)

                staged_rows = env.vault_store.list_active_staged("p_owner")
                self.assertEqual(len(staged_rows), 1)
                self.assertIn("Confidential Medical Report", staged_rows[0]["extracted_text"])
                staged_dump = json.dumps(staged_rows, ensure_ascii=False)
                self.assertNotIn(secret_pw, staged_dump)
                self.assertNotIn(wrong_pw, staged_dump)

                joined_logs = "\n".join(log_records)
                self.assertNotIn(secret_pw, joined_logs)
                self.assertNotIn(wrong_pw, joined_logs)

    def test_disk_full_and_readonly_leave_no_file_or_row(self) -> None:
        waha = _FakeWahaFileServer()
        self.addCleanup(waha.close)
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            with _BridgeEnv(data_dir, waha, seed_people=True) as env:
                stg = env.vault_service.stage_incoming_file(
                    data=_make_pdf_bytes("disk test"),
                    owner_person_id="p_owner",
                    owner_name="房主甲",
                    chat_id="601000000001@c.us",
                    chat_type="dm",
                )
                self.assertTrue(stg.ok)
                env.backend.caller = "房主甲"

                # Simulate disk full (ENOSPC = 28)
                with patch("butler.vault.os.fsync", side_effect=OSError(28, "No space left on device")):
                    res_full = env.backend.execute("vault_save", {"staging_id": stg.staging_id, "title": "满了"})
                self.assertFalse(res_full["ok"])
                self.assertIn("满了", res_full["error"])
                self.assertEqual(list((data_dir / "vault").iterdir()), [])
                self.assertEqual(env.vault_store.list_documents(), [])

                # Simulate read-only disk
                with patch("butler.vault.os.replace", side_effect=PermissionError(13, "Read-only")):
                    res_ro = env.backend.execute("vault_save", {"staging_id": stg.staging_id, "title": "只读"})
                self.assertFalse(res_ro["ok"])
                self.assertIn("只读", res_ro["error"])
                self.assertEqual(list((data_dir / "vault").iterdir()), [])
                self.assertEqual(env.vault_store.list_documents(), [])

    def test_multilingual_search_permissions_delete_restore_and_byte_exact_send(self) -> None:
        waha = _FakeWahaFileServer()
        self.addCleanup(waha.close)
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            with _BridgeEnv(data_dir, waha, seed_people=True) as env:
                house_pdf = _make_pdf_bytes("House Insurance Policy Rumah Insurans\nRef 9988")
                passport_pdf = _make_pdf_bytes("Passport Malaysia")

                # Family member乙 saves a shared file
                s1 = env.vault_service.stage_incoming_file(
                    data=house_pdf,
                    owner_person_id="p_family",
                    owner_name="家人乙",
                    chat_id="601000000002@c.us",
                    chat_type="dm",
                    original_filename="house.pdf",
                )
                env.backend.caller = "家人乙"
                env.backend.chat_type = "dm"
                env.backend.chat_id = "601000000002@c.us"
                r1 = env.backend.execute("vault_save", {"staging_id": s1.staging_id, "title": "房屋保险单", "tags": "保险,房屋"})
                self.assertTrue(r1["ok"])
                shared_id = r1["doc_id"]

                # Family member乙 saves a passport -> automatically private & sensitive
                s2 = env.vault_service.stage_incoming_file(
                    data=passport_pdf,
                    owner_person_id="p_family",
                    owner_name="家人乙",
                    chat_id="601000000002@c.us",
                    chat_type="dm",
                    original_filename="passport.pdf",
                )
                r2 = env.backend.execute("vault_save", {"staging_id": s2.staging_id, "title": "我的护照"})
                self.assertTrue(r2["ok"])
                self.assertEqual(r2["visibility"], "private")
                self.assertEqual(r2["title"], "[SENSITIVE]")
                priv_id = r2["doc_id"]

                # Reordered search in Chinese, English, Malay
                for q in ("保险 房屋", "insurance house", "insurans rumah"):
                    f_res = env.backend.execute("vault_find", {"query": q})
                    self.assertTrue(f_res["ok"])
                    self.assertEqual(f_res["documents"][0]["doc_id"], shared_id, f"query={q}")

                # Another person (owner甲) sees priv_id ONLY under others_private in DM
                env.backend.caller = "房主甲"
                env.backend.chat_type = "dm"
                env.backend.chat_id = "601000000001@c.us"
                f_other_dm = env.backend.execute("vault_find", {"query": "护照"})
                self.assertEqual(f_other_dm["documents"], [])
                self.assertEqual(f_other_dm["others_private"][0]["doc_id"], priv_id)
                self.assertEqual(f_other_dm["others_private"][0]["owner"], "家人乙")

                # In group chat, others_private is hidden
                env.backend.chat_type = "group"
                env.backend.chat_id = "1200000001@g.us"
                f_other_grp = env.backend.execute("vault_find", {"query": "护照"})
                self.assertEqual(f_other_grp["documents"], [])
                self.assertNotIn("others_private", f_other_grp)

                # Sending another person's private file -> not_available, never sent
                send_other = env.backend.execute("vault_send", {"doc_id": priv_id, "to": "dm"})
                self.assertFalse(send_other["ok"])
                self.assertEqual(send_other["status"], "not_available")
                self.assertEqual(waha.sent_files, [])

                # Private file cannot be sent to group even by its owner
                env.backend.caller = "家人乙"
                env.backend.chat_type = "group"
                env.backend.chat_id = "1200000001@g.us"
                send_grp = env.backend.execute("vault_send", {"doc_id": priv_id, "to": "here"})
                self.assertFalse(send_grp["ok"])
                self.assertEqual(send_grp["status"], "no_permission")
                self.assertIn("私聊", send_grp["error"])
                self.assertEqual(waha.sent_files, [])

                # Owner CAN ask in group with to='dm' -> sent to owner's private chat byte-for-byte
                send_dm = env.backend.execute("vault_send", {"doc_id": priv_id, "to": "dm"})
                self.assertTrue(send_dm["ok"])
                self.assertEqual(waha.sent_files[-1]["chatId"], "601000000002@c.us")
                self.assertEqual(waha.sent_files[-1]["data"], passport_pdf)

                # Missing wa_msg_id -> unconfirmed
                waha.send_file_mode = "no_id"
                send_noid = env.backend.execute("vault_send", {"doc_id": shared_id, "to": "dm"})
                self.assertFalse(send_noid["ok"])
                self.assertEqual(send_noid["status"], "unconfirmed")

                # Timeout -> unconfirmed and NOT retried
                waha.sent_files.clear()
                waha.send_file_mode = "timeout"
                env.client.timeout = 0.2
                send_to = env.backend.execute("vault_send", {"doc_id": shared_id, "to": "dm"})
                self.assertFalse(send_to["ok"])
                self.assertEqual(send_to["status"], "unconfirmed")
                self.assertEqual(len(waha.sent_files), 1)
                waha.send_file_mode = "ok"
                env.client.timeout = 5.0

                # Permission matrix for vault_manage:
                # 1) House owner cannot edit/delete someone else's private file
                env.backend.caller = "房主甲"
                m_priv_denied = env.backend.execute("vault_manage", {"action": "delete", "doc_id": priv_id})
                self.assertFalse(m_priv_denied["ok"])
                self.assertEqual(m_priv_denied["status"], "no_permission")

                # 2) Non-owner family member丁 cannot edit/delete 家人乙's shared file
                env.backend.caller = "家人丁"
                m_shared_denied = env.backend.execute("vault_manage", {"action": "delete", "doc_id": shared_id})
                self.assertFalse(m_shared_denied["ok"])
                self.assertEqual(m_shared_denied["status"], "no_permission")

                # 3) House owner甲 CAN delete and restore 家人乙's shared file
                env.backend.caller = "房主甲"
                m_del = env.backend.execute("vault_manage", {"action": "delete", "doc_id": shared_id})
                self.assertTrue(m_del["ok"])
                f_after_del = env.backend.execute("vault_find", {"query": "房屋保险"})
                self.assertEqual(f_after_del["documents"], [])
                self.assertEqual(f_after_del["deleted"][0]["doc_id"], shared_id)

                m_rest = env.backend.execute("vault_manage", {"action": "restore", "doc_id": shared_id})
                self.assertTrue(m_rest["ok"])
                f_after_rest = env.backend.execute("vault_find", {"query": "房屋保险"})
                self.assertEqual(f_after_rest["documents"][0]["doc_id"], shared_id)

                # 4) Saver乙 can update title & tags of shared file
                env.backend.caller = "家人乙"
                m_upd = env.backend.execute(
                    "vault_manage",
                    {"action": "update", "doc_id": shared_id, "title": "2026房屋保险单", "tags": "保险,房子,2026"},
                )
                self.assertTrue(m_upd["ok"])
                self.assertEqual(m_upd["document"]["title"], "2026房屋保险单")

    def test_app_runtime_wires_vault_tools_and_closes_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            ps = PeopleStore(data_dir / "butler.db")
            ps.add_person("p_owner", "测试主人", "owner")
            ps.close()

            settings = app.load_app_settings(
                env={
                    "WHATSAPP_HOOK_HMAC_KEY": "test-hmac-key",
                    "BUTLER_DATA_DIR": str(data_dir),
                    "BUTLER_WEBHOOK_PORT": "0",
                    "BUTLER_FILE_SCAN": "off",
                    "BUTLER_FILE_MAX_MB": "10",
                },
                env_file=Path("nonexistent.env"),
            )
            self.assertEqual(settings.file_scan_mode, "off")
            self.assertEqual(settings.file_max_bytes, 10 * 1024 * 1024)
            rt = app.build_app_runtime(settings)
            try:
                self.assertIsNotNone(rt.vault_store)
                avail = rt.server.controller.sandbox.available_tools()
                for tname in ("vault_find", "vault_save", "vault_send", "vault_manage"):
                    self.assertIn(tname, avail)
            finally:
                rt.close()

    def test_waha_client_send_file_timeout_raises_waha_timeout(self) -> None:
        waha = _FakeWahaFileServer()
        self.addCleanup(waha.close)
        waha.send_file_mode = "timeout"
        waha.timeout_delay = 0.6
        client = WahaClient(base_url=waha.base_url, api_key="k", timeout=0.15)
        with self.assertRaises(WahaTimeoutError):
            client.send_file("601000000001@c.us", b"abc", filename="a.pdf", mimetype="application/pdf")


if __name__ == "__main__":
    unittest.main()
