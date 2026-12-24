"""Comprehensive tests for Feature 4: family and personal Google calendars via Home Assistant."""

from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import re
import socket
import struct
import tempfile
import threading
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from butler import admin, app
from butler.backend import LiveBackend
from butler.calendars import (
    CalendarService,
    CalendarStore,
    register_calendar_tools,
    spoken_span,
)
from butler.ha_client import (
    HAAuthError,
    HAClient,
    HAConnectionError,
    HAError,
    HAInvalidResponseError,
    HANotFoundError,
)
from butler.identity import PeopleStore, PersonRegistry

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_TZ_PLUS8 = timezone(timedelta(hours=8))
_LATIN_RE = re.compile(r"[A-Za-z]")
_TEST_TOKEN = "FAKE_CALENDAR_TOKEN_ABC_123456"
_FIXED_NOW = datetime(2026, 12, 22, 10, 0, 0, tzinfo=_TZ_PLUS8)


def _free_closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse_iso_dt(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_TZ_PLUS8)
    return dt.astimezone(_TZ_PLUS8)


def _event_overlaps_window(ev: dict[str, Any], w_start: datetime, w_end: datetime) -> bool:
    s_obj = ev.get("start") or {}
    e_obj = ev.get("end") or {}
    if isinstance(s_obj, dict) and "date" in s_obj:
        sd = date.fromisoformat(str(s_obj["date"]))
        ed = date.fromisoformat(str(e_obj["date"])) if isinstance(e_obj, dict) and "date" in e_obj else sd + timedelta(days=1)
        ev_s = datetime(sd.year, sd.month, sd.day, 0, 0, 0, tzinfo=_TZ_PLUS8)
        ev_e = datetime(ed.year, ed.month, ed.day, 0, 0, 0, tzinfo=_TZ_PLUS8)
    else:
        s_raw = s_obj.get("dateTime") if isinstance(s_obj, dict) else str(s_obj)
        e_raw = e_obj.get("dateTime") if isinstance(e_obj, dict) else str(e_obj)
        ev_s = _parse_iso_dt(str(s_raw))
        ev_e = _parse_iso_dt(str(e_raw))
    return ev_s < w_end and w_start < ev_e


def _ws_send_server_frame(conn: socket.socket, opcode: int, payload: bytes) -> None:
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(length)
    elif length < 65536:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    conn.sendall(bytes(header) + payload)


def _ws_send_server_json(conn: socket.socket, obj: dict[str, Any]) -> None:
    _ws_send_server_frame(conn, 0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _ws_recv_exact(conn: socket.socket, buf: bytearray, n: int) -> bytes:
    while len(buf) < n:
        chunk = conn.recv(max(4096, n - len(buf)))
        if not chunk:
            raise EOFError("client closed")
        buf.extend(chunk)
    out = bytes(buf[:n])
    del buf[:n]
    return out


def _ws_recv_client_json(conn: socket.socket, buf: bytearray) -> dict[str, Any]:
    while True:
        b0, b1 = _ws_recv_exact(conn, buf, 2)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", _ws_recv_exact(conn, buf, 2))
        elif length == 127:
            (length,) = struct.unpack("!Q", _ws_recv_exact(conn, buf, 8))
        mask = _ws_recv_exact(conn, buf, 4) if masked else b""
        data = _ws_recv_exact(conn, buf, length) if length > 0 else b""
        if masked:
            data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        if opcode == 0x8:
            raise EOFError("ws close")
        if opcode == 0xA:
            continue
        if opcode == 0x9:
            _ws_send_server_frame(conn, 0xA, data)
            continue
        if opcode == 0x1:
            return json.loads(data.decode("utf-8"))


class _FakeHACalendarServer:
    """Fake Home Assistant HTTP + RFC 6455 WebSocket server for calendar tests."""

    def __init__(self, token: str = _TEST_TOKEN) -> None:
        self.token = token
        self.lock = threading.Lock()
        self._uid_seq = 0
        self.states: dict[str, dict[str, Any]] = {
            "calendar.family_home": {
                "entity_id": "calendar.family_home",
                "state": "off",
                "attributes": {"friendly_name": "家庭共享日历", "supported_features": 3},
            },
            "calendar.person_a": {
                "entity_id": "calendar.person_a",
                "state": "off",
                "attributes": {"friendly_name": "阿明日历", "supported_features": 3},
            },
            "calendar.person_b": {
                "entity_id": "calendar.person_b",
                "state": "off",
                "attributes": {"friendly_name": "小芳日历", "supported_features": 3},
            },
            "calendar.readonly_holiday": {
                "entity_id": "calendar.readonly_holiday",
                "state": "off",
                "attributes": {"friendly_name": "公共假日", "supported_features": 0},
            },
            "calendar.offline_cal": {
                "entity_id": "calendar.offline_cal",
                "state": "unavailable",
                "attributes": {"friendly_name": "离线日历", "supported_features": 3},
            },
            "light.dummy": {
                "entity_id": "light.dummy",
                "state": "off",
                "attributes": {"friendly_name": "测试灯"},
            },
        }
        self.events: dict[str, list[dict[str, Any]]] = {
            "calendar.family_home": [],
            "calendar.person_a": [],
            "calendar.person_b": [],
            "calendar.readonly_holiday": [],
            "calendar.offline_cal": [],
        }
        self.create_calls: list[dict[str, Any]] = []
        self.delete_calls: list[dict[str, Any]] = []
        self.list_calls: list[dict[str, Any]] = []
        self.create_delay_s: float = 0.0
        self.delete_delay_s: float = 0.0
        self.silent_create: bool = False
        self.silent_delete: bool = False
        self.fail_create_status: int | None = None
        self.fail_list_status: int | None = None
        self.fail_delete_ws: dict[str, str] | None = None
        self.ws_drop_on_delete: bool = False
        self.ws_send_ping_before_result: bool = False
        self.ws_coalesce_auth_required: bool = False
        self.ws_auth_pad_len: int = 0
        self.force_non_json_paths: set[str] = set()
        self.pending_timers: list[threading.Timer] = []
        self.return_utc_on_list: bool = False

        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _write_raw(
                self,
                code: int,
                body: str,
                content_type: str = "application/json; charset=utf-8",
            ) -> None:
                raw = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                self.close_connection = True

            def _write_json(self, code: int, obj: Any) -> None:
                self._write_raw(code, json.dumps(obj, ensure_ascii=False))

            def _check_auth(self) -> bool:
                if (self.headers.get("Authorization") or "") != f"Bearer {parent.token}":
                    self._write_json(401, {"message": "401: Unauthorized"})
                    return False
                return True

            def _handle_websocket(self) -> None:
                ws_key = self.headers.get("Sec-WebSocket-Key") or ""
                accept = base64.b64encode(
                    hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()
                ).decode("ascii")
                resp_headers = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n"
                    "\r\n"
                ).encode("ascii")

                auth_req_msg: dict[str, Any] = {"type": "auth_required", "ha_version": "2026.11.2"}
                with parent.lock:
                    coalesce = parent.ws_coalesce_auth_required
                    pad_len = parent.ws_auth_pad_len
                if pad_len > 0:
                    auth_req_msg["pad"] = "x" * pad_len

                conn = self.connection
                conn.settimeout(5.0)
                if coalesce:
                    payload = json.dumps(auth_req_msg, ensure_ascii=False).encode("utf-8")
                    hdr = bytearray([0x81])
                    if len(payload) < 126:
                        hdr.append(len(payload))
                    elif len(payload) < 65536:
                        hdr.append(126)
                        hdr.extend(struct.pack("!H", len(payload)))
                    else:
                        hdr.append(127)
                        hdr.extend(struct.pack("!Q", len(payload)))
                    conn.sendall(resp_headers + bytes(hdr) + payload)
                else:
                    conn.sendall(resp_headers)
                    _ws_send_server_json(conn, auth_req_msg)

                buf = bytearray()
                try:
                    auth_msg = _ws_recv_client_json(conn, buf)
                    if auth_msg.get("type") != "auth" or auth_msg.get("access_token") != parent.token:
                        _ws_send_server_json(
                            conn,
                            {"type": "auth_invalid", "message": "Invalid access token"},
                        )
                        return
                    _ws_send_server_json(conn, {"type": "auth_ok", "ha_version": "2026.11.2"})

                    cmd = _ws_recv_client_json(conn, buf)
                    msg_id = cmd.get("id", 1)
                    with parent.lock:
                        send_ping = parent.ws_send_ping_before_result
                        drop = parent.ws_drop_on_delete
                        fail_ws = copy.deepcopy(parent.fail_delete_ws)
                        parent.delete_calls.append(copy.deepcopy(cmd))
                    if drop:
                        return
                    if send_ping:
                        _ws_send_server_frame(conn, 0x9, b"hb")
                        # Wait for Pong (handled inside _ws_recv_client_json? just peek/skip)
                        b0, b1 = _ws_recv_exact(conn, buf, 2)
                        plen = b1 & 0x7F
                        pmask = _ws_recv_exact(conn, buf, 4) if (b1 & 0x80) else b""
                        _ = _ws_recv_exact(conn, buf, plen)
                        if (b0 & 0x0F) != 0xA:
                            return

                    if fail_ws is not None:
                        _ws_send_server_json(
                            conn,
                            {"id": msg_id, "type": "result", "success": False, "error": fail_ws},
                        )
                        return

                    if cmd.get("type") != "calendar/event/delete":
                        _ws_send_server_json(
                            conn,
                            {
                                "id": msg_id,
                                "type": "result",
                                "success": False,
                                "error": {"code": "unknown_command", "message": "Unknown command"},
                            },
                        )
                        return

                    if "recurrence_id" in cmd and cmd["recurrence_id"] is None:
                        _ws_send_server_json(
                            conn,
                            {
                                "id": msg_id,
                                "type": "result",
                                "success": False,
                                "error": {"code": "invalid_format", "message": "recurrence_id must be str"},
                            },
                        )
                        return

                    eid = str(cmd.get("entity_id") or "").lower()
                    uid = str(cmd.get("uid") or "")
                    rec_id = str(cmd.get("recurrence_id") or "")
                    with parent.lock:
                        silent = parent.silent_delete
                        delay = parent.delete_delay_s
                    if not silent:
                        if delay > 0:
                            timer = threading.Timer(
                                delay,
                                parent._apply_delete,
                                args=(eid, uid, rec_id),
                            )
                            timer.daemon = True
                            with parent.lock:
                                parent.pending_timers.append(timer)
                            timer.start()
                        else:
                            parent._apply_delete(eid, uid, rec_id)
                    _ws_send_server_json(
                        conn,
                        {"id": msg_id, "type": "result", "success": True, "result": None},
                    )
                except (EOFError, OSError, json.JSONDecodeError):
                    pass
                finally:
                    self.close_connection = True

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                if path == "/api/websocket" and (self.headers.get("Upgrade") or "").lower() == "websocket":
                    self._handle_websocket()
                    return
                if not self._check_auth():
                    return
                if path in parent.force_non_json_paths:
                    self._write_raw(200, "<html>not json</html>", "text/html")
                    return
                if path == "/api/states":
                    with parent.lock:
                        payload = [copy.deepcopy(v) for v in parent.states.values()]
                    self._write_json(200, payload)
                    return
                if path.startswith("/api/states/"):
                    eid = urllib.parse.unquote(path[len("/api/states/") :]).lower()
                    with parent.lock:
                        st = copy.deepcopy(parent.states.get(eid))
                    if st is None:
                        self._write_json(404, {"message": "Entity not found"})
                        return
                    self._write_json(200, st)
                    return
                if path.startswith("/api/calendars/"):
                    eid = urllib.parse.unquote(path[len("/api/calendars/") :]).lower()
                    qs = urllib.parse.parse_qs(parsed.query)
                    start_s = (qs.get("start") or [""])[0]
                    end_s = (qs.get("end") or [""])[0]
                    with parent.lock:
                        parent.list_calls.append({"entity_id": eid, "start": start_s, "end": end_s})
                        fail_code = parent.fail_list_status
                        as_utc = parent.return_utc_on_list
                        cal_events = copy.deepcopy(parent.events.get(eid))
                    if fail_code is not None:
                        self._write_json(fail_code, {"message": f"list error {fail_code}"})
                        return
                    if cal_events is None:
                        self._write_json(404, {"message": "Calendar not found"})
                        return
                    try:
                        w_start = _parse_iso_dt(start_s)
                        w_end = _parse_iso_dt(end_s)
                    except ValueError:
                        self._write_json(400, {"message": "Invalid start or end"})
                        return
                    matched = [ev for ev in cal_events if _event_overlaps_window(ev, w_start, w_end)]
                    if as_utc:
                        for ev in matched:
                            for k in ("start", "end"):
                                if isinstance(ev.get(k), dict) and "dateTime" in ev[k]:
                                    dt = _parse_iso_dt(ev[k]["dateTime"]).astimezone(timezone.utc)
                                    ev[k]["dateTime"] = dt.isoformat().replace("+00:00", "Z")
                    self._write_json(200, matched)
                    return
                self._write_json(404, {"message": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_auth():
                    return
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
                data = json.loads(raw) if raw else {}
                if path in parent.force_non_json_paths:
                    self._write_raw(200, "<html>not json</html>", "text/html")
                    return
                if path == "/api/services/calendar/create_event":
                    with parent.lock:
                        parent.create_calls.append(copy.deepcopy(data))
                        fail_code = parent.fail_create_status
                        silent = parent.silent_create
                        delay = parent.create_delay_s
                    if fail_code is not None:
                        self._write_json(fail_code, {"message": f"create error {fail_code}"})
                        return
                    if not silent:
                        if delay > 0:
                            timer = threading.Timer(delay, parent._apply_create, args=(data,))
                            timer.daemon = True
                            with parent.lock:
                                parent.pending_timers.append(timer)
                            timer.start()
                        else:
                            parent._apply_create(data)
                    self._write_json(200, [])
                    return
                self._write_json(404, {"message": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def _next_uid(self) -> str:
        self._uid_seq += 1
        return f"google_real_uid_secret_{self._uid_seq:04d}"

    def _apply_create(self, data: dict[str, Any]) -> None:
        eid = str(data.get("entity_id") or "").lower()
        with self.lock:
            uid = self._next_uid()
            if "start_date" in data:
                ev: dict[str, Any] = {
                    "uid": uid,
                    "summary": str(data.get("summary") or ""),
                    "start": {"date": str(data["start_date"])},
                    "end": {"date": str(data["end_date"])},
                }
            else:
                ev = {
                    "uid": uid,
                    "summary": str(data.get("summary") or ""),
                    "start": {"dateTime": str(data["start_date_time"])},
                    "end": {"dateTime": str(data["end_date_time"])},
                }
            if data.get("description"):
                ev["description"] = str(data["description"])
            if data.get("location"):
                ev["location"] = str(data["location"])
            self.events.setdefault(eid, []).append(ev)

    def _apply_delete(self, eid: str, uid: str, rec_id: str) -> None:
        with self.lock:
            cur = self.events.get(eid, [])
            kept: list[dict[str, Any]] = []
            for ev in cur:
                if ev.get("uid") == uid and (not rec_id or ev.get("recurrence_id") == rec_id):
                    continue
                kept.append(ev)
            self.events[eid] = kept

    def seed_event(self, entity_id: str, event: dict[str, Any]) -> None:
        with self.lock:
            self.events.setdefault(entity_id.lower(), []).append(copy.deepcopy(event))

    def list_raw_events(self, entity_id: str) -> list[dict[str, Any]]:
        with self.lock:
            return copy.deepcopy(self.events.get(entity_id.lower(), []))

    def close(self) -> None:
        with self.lock:
            timers = list(self.pending_timers)
            self.pending_timers.clear()
        for t in timers:
            t.cancel()
        for t in timers:
            t.join(timeout=1.0)
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _seed_household(db_path: Path) -> tuple[PeopleStore, PersonRegistry, CalendarStore]:
    people = PeopleStore(db_path)
    people.add_person("p_owner", "阿明", "owner", default_room="书房")
    people.add_person("p_fam", "小芳", "family", default_room="北卧")
    people.add_person("p_sec", "老陈", "security", default_room="门卫室")
    reg = PersonRegistry(people_store=people, sqlite_path=db_path)
    cal = CalendarStore(db_path)
    cal.set_family_calendar("calendar.family_home")
    cal.set_person_calendar("p_owner", "calendar.person_a")
    cal.set_person_calendar("p_fam", "calendar.person_b")
    return people, reg, cal


def _run_admin(args: list[str], env: dict[str, str] | None = None) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = admin.main(args, env=env or {}, env_file=Path("nonexistent.env"))
    return code, out.getvalue(), err.getvalue()


class TestHAClientCalendarHTTPAndWS(unittest.TestCase):
    def setUp(self) -> None:
        self.ha = _FakeHACalendarServer()
        self.addCleanup(self.ha.close)
        self.client = HAClient(self.ha.base_url, _TEST_TOKEN, timeout=2.0)

    def test_list_create_delete_and_ws_edge_cases(self) -> None:
        self.ha.ws_send_ping_before_result = True
        self.ha.ws_coalesce_auth_required = True
        self.ha.ws_auth_pad_len = 220  # >126 bytes payload triggers 16-bit frame length

        self.client.create_calendar_event(
            "calendar.family_home",
            summary="家庭聚餐",
            start_date_time="2026-12-23T18:00:00+08:00",
            end_date_time="2026-12-23T20:00:00+08:00",
            description="楼下餐厅",
        )
        evs = self.client.get_calendar_events(
            "calendar.family_home",
            "2026-12-23T00:00:00+08:00",
            "2026-12-24T00:00:00+08:00",
        )
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["summary"], "家庭聚餐")
        uid = evs[0]["uid"]
        self.client.delete_calendar_event("calendar.family_home", uid=uid)
        self.assertEqual(self.ha.list_raw_events("calendar.family_home"), [])
        self.assertNotIn("recurrence_id", self.ha.delete_calls[-1])

    def test_ws_errors_and_token_redaction(self) -> None:
        bad = HAClient(self.ha.base_url, "SECRET_WRONG_TOKEN_999", timeout=1.5)
        with self.assertRaises(HAAuthError) as ctx:
            bad.delete_calendar_event("calendar.family_home", uid="u1")
        self.assertNotIn("SECRET_WRONG_TOKEN_999", str(ctx.exception))

        self.ha.fail_delete_ws = {"code": "not_found", "message": f"missing {_TEST_TOKEN}"}
        with self.assertRaises(HANotFoundError) as ctx2:
            self.client.delete_calendar_event("calendar.family_home", uid="u1")
        self.assertNotIn(_TEST_TOKEN, str(ctx2.exception))

        self.ha.fail_delete_ws = {"code": "failed", "message": "boom"}
        with self.assertRaises(HAError):
            self.client.delete_calendar_event("calendar.family_home", uid="u1")

        self.ha.fail_delete_ws = None
        self.ha.ws_drop_on_delete = True
        with self.assertRaises(HAConnectionError):
            self.client.delete_calendar_event("calendar.family_home", uid="u1")
        self.ha.ws_drop_on_delete = False

        self.ha.force_non_json_paths.add("/api/calendars/calendar.family_home")
        with self.assertRaises(HAInvalidResponseError):
            self.client.get_calendar_events(
                "calendar.family_home",
                "2026-12-23T00:00:00+08:00",
                "2026-12-24T00:00:00+08:00",
            )


class TestCalendarAdminCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "butler.db"
        self.ha = _FakeHACalendarServer()
        self.addCleanup(self.ha.close)
        people = PeopleStore(self.db_path)
        people.add_person("p_owner", "阿明", "owner")
        people.add_person("p_fam", "小芳", "family")
        people.close()
        self.env = {"HA_URL": self.ha.base_url, "HA_TOKEN": _TEST_TOKEN}

    def test_available_set_list_and_errors(self) -> None:
        code, out, err = _run_admin(["--db", str(self.db_path), "calendars", "available"], env=self.env)
        self.assertEqual(code, 0, err)
        self.assertIn("calendar.family_home", out)
        self.assertIn("可写入（新建/删除）", out)
        self.assertIn("calendar.readonly_holiday", out)
        self.assertIn("只读（不可写入）", out)

        code, out, _ = _run_admin(["--db", str(self.db_path), "calendars", "list"])
        self.assertEqual(code, 0)
        self.assertIn("还没有设置", out)

        code, out, err = _run_admin(["--db", str(self.db_path), "calendars", "set", "family", "calendar.family_home"])
        self.assertEqual(code, 0, err)
        code, out, err = _run_admin(["--db", str(self.db_path), "calendars", "set", "p_owner", "calendar.person_a"])
        self.assertEqual(code, 0, err)

        code, out, err = _run_admin(["--db", str(self.db_path), "calendars", "list"])
        self.assertEqual(code, 0, err)
        self.assertIn("家庭日历", out)
        self.assertIn("calendar.family_home", out)
        self.assertIn("阿明(p_owner)", out)
        self.assertIn("calendar.person_a", out)

        code, _, err = _run_admin(["--db", str(self.db_path), "calendars", "set", "p_ghost", "calendar.person_b"])
        self.assertEqual(code, 1)
        self.assertIn("找不到成员", err)

        code, _, err = _run_admin(["--db", str(self.db_path), "calendars", "set", "family", "light.dummy"])
        self.assertEqual(code, 1)
        self.assertIn("格式不对", err)


class TestCalendarServiceBehavior(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "butler.db"
        self.ha = _FakeHACalendarServer()
        self.addCleanup(self.ha.close)
        self.people, self.reg, self.cal_store = _seed_household(self.db_path)
        self.addCleanup(self.people.close)
        self.addCleanup(self.reg.close)
        self.addCleanup(self.cal_store.close)
        self.client = HAClient(self.ha.base_url, _TEST_TOKEN, timeout=2.0)
        self.backend = LiveBackend(caller="阿明", chat_type="dm", person_registry=self.reg)
        self.service = CalendarService(
            ha_client=self.client,
            calendar_store=self.cal_store,
            backend=self.backend,
            confirm_timeout_seconds=0.6,
            poll_interval_seconds=0.05,
            clock=lambda: _FIXED_NOW,
        )
        register_calendar_tools(self.backend, self.service)

    def _assert_zh_only(self, text: str) -> None:
        self.assertTrue(text)
        self.assertIsNone(_LATIN_RE.search(text), f"expected pure Chinese, got: {text!r}")

    def test_unmapped_calendar_reports_not_configured(self) -> None:
        db2 = Path(self.tmp.name) / "unmapped.db"
        p2 = PeopleStore(db2)
        p2.add_person("p_a", "阿明", "owner")
        r2 = PersonRegistry(people_store=p2, sqlite_path=db2)
        c2 = CalendarStore(db2)
        self.addCleanup(p2.close)
        self.addCleanup(r2.close)
        self.addCleanup(c2.close)
        b2 = LiveBackend(caller="阿明", chat_type="dm", person_registry=r2)
        s2 = CalendarService(ha_client=self.client, calendar_store=c2, backend=b2)
        register_calendar_tools(b2, s2)
        for cal in ("family", "personal"):
            res = b2.execute("calendar_manage", {"action": "list", "calendar": cal})
            self.assertIs(res["ok"], False)
            self.assertEqual(res["status"], "not_available")
            self._assert_zh_only(res["error"])

    def test_permissions_two_people_group_and_roles(self) -> None:
        # Owner creates personal event
        self.backend.caller = "阿明"
        self.backend.chat_type = "dm"
        c_res = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "personal",
                "title": "阿明牙医",
                "start": "2026-12-23T14:00:00+08:00",
                "end": "2026-12-23T15:00:00+08:00",
            },
        )
        self.assertIs(c_res["ok"], True)
        owner_ev_id = c_res["event_id"]

        # Second person (小芳) cannot see, update, delete, or restore 阿明's event
        self.backend.caller = "小芳"
        l_res = self.backend.execute("calendar_manage", {"action": "list", "calendar": "personal"})
        self.assertIs(l_res["ok"], True)
        self.assertEqual(l_res["events"], [])
        for act in ("delete", "update", "restore"):
            res = self.backend.execute(
                "calendar_manage",
                {"action": act, "calendar": "personal", "event_id": owner_ev_id, "title": "偷改"},
            )
            self.assertIs(res["ok"], False)
            self._assert_zh_only(res["error"])

        # Group chat: family works, personal refused
        self.backend.chat_type = "group"
        g_pers = self.backend.execute("calendar_manage", {"action": "list", "calendar": "personal"})
        self.assertIs(g_pers["ok"], False)
        self.assertEqual(g_pers["status"], "denied")
        self.assertIn("群聊", g_pers["error"])
        self._assert_zh_only(g_pers["error"])

        g_fam = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "全家吃火锅",
                "start": "2026-12-24T19:00:00+08:00",
                "end": "2026-12-24T21:00:00+08:00",
            },
        )
        self.assertIs(g_fam["ok"], True)

        # Security and unknown callers denied
        self.backend.chat_type = "dm"
        for caller in ("老陈", "陌生人"):
            self.backend.caller = caller
            for cal in ("family", "personal"):
                res = self.backend.execute("calendar_manage", {"action": "list", "calendar": cal})
                self.assertIs(res["ok"], False)
                self.assertIn(res["status"], ("denied", "no_permission"))
                self._assert_zh_only(res["error"])

    def test_all_time_shapes_and_utc_conversion(self) -> None:
        self.ha.return_utc_on_list = True
        # Timed event returned as UTC by HA is converted back to +08:00
        r1 = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "下午开会",
                "start": "2026-12-23T15:00:00+08:00",
                "end": "2026-12-23T16:30:00+08:00",
            },
        )
        self.assertIs(r1["ok"], True)
        self.assertEqual(r1["event"]["start"], "2026-12-23T15:00:00+08:00")
        self.assertEqual(r1["event"]["end"], "2026-12-23T16:30:00+08:00")

        # Single-day all-day event (inclusive in tool, exclusive in HA)
        r2 = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "休假一天",
                "start": "2026-12-25",
                "end": "2026-12-25",
                "all_day": True,
            },
        )
        self.assertIs(r2["ok"], True)
        self.assertEqual(r2["event"]["start"], "2026-12-25")
        self.assertEqual(r2["event"]["end"], "2026-12-25")
        self.assertIs(r2["event"]["all_day"], True)
        self.assertEqual(self.ha.create_calls[-1]["end_date"], "2026-12-26")

        # Multi-day all-day event
        r3 = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "家庭出游",
                "start": "2026-12-26",
                "end": "2026-12-28",
                "all_day": True,
            },
        )
        self.assertIs(r3["ok"], True)
        self.assertEqual(r3["event"]["start"], "2026-12-26")
        self.assertEqual(r3["event"]["end"], "2026-12-28")
        self.assertEqual(self.ha.create_calls[-1]["end_date"], "2026-12-29")

        # All-day event given as midnight-to-midnight ISO timestamps (exclusive end)
        r3b = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "单日全天放假",
                "start": "2026-12-31T00:00:00+08:00",
                "end": "2027-01-01T00:00:00+08:00",
                "all_day": True,
            },
        )
        self.assertIs(r3b["ok"], True)
        self.assertEqual(r3b["event"]["start"], "2026-12-31")
        self.assertEqual(r3b["event"]["end"], "2026-12-31")
        self.assertEqual(self.ha.create_calls[-1]["start_date"], "2026-12-31")
        self.assertEqual(self.ha.create_calls[-1]["end_date"], "2027-01-01")

        # Overnight timed event
        r4 = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "跨夜值班",
                "start": "2026-12-29T22:00:00+08:00",
                "end": "2026-12-30T06:00:00+08:00",
            },
        )
        self.assertIs(r4["ok"], True)
        self.assertEqual(r4["event"]["end"], "2026-12-30T06:00:00+08:00")

        # Multi-day timed event
        r5 = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "两天培训",
                "start": "2027-01-02T09:00:00+08:00",
                "end": "2027-01-04T17:00:00+08:00",
            },
        )
        self.assertIs(r5["ok"], True)
        self.assertEqual(r5["event"]["end"], "2027-01-04T17:00:00+08:00")

        # List with date-only range_end includes all-day event on that day
        listed = self.backend.execute(
            "calendar_manage",
            {"action": "list", "calendar": "family", "range_start": "2026-12-25", "range_end": "2026-12-25"},
        )
        self.assertIs(listed["ok"], True)
        self.assertEqual([e["title"] for e in listed["events"]], ["休假一天"])

    def test_slow_readback_and_unconfirmed(self) -> None:
        self.ha.create_delay_s = 0.2
        ok_res = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "慢同步测试",
                "start": "2026-12-23T10:00:00+08:00",
                "end": "2026-12-23T11:00:00+08:00",
            },
        )
        self.assertIs(ok_res["ok"], True)
        ev_id = ok_res["event_id"]

        self.ha.create_delay_s = 0.0
        self.ha.silent_create = True
        unconf_c = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "看不见的日程",
                "start": "2026-12-23T12:00:00+08:00",
                "end": "2026-12-23T13:00:00+08:00",
            },
        )
        self.ha.silent_create = False
        self.assertIs(unconf_c["ok"], False)
        self.assertEqual(unconf_c["status"], "unconfirmed")
        self.assertIn("不确定", unconf_c["error"])
        self._assert_zh_only(unconf_c["error"])

        self.ha.silent_delete = True
        unconf_d = self.backend.execute(
            "calendar_manage",
            {"action": "delete", "calendar": "family", "event_id": ev_id},
        )
        self.ha.silent_delete = False
        self.assertIs(unconf_d["ok"], False)
        self.assertEqual(unconf_d["status"], "unconfirmed")
        self.assertIn("不确定", unconf_d["error"])
        self._assert_zh_only(unconf_d["error"])

    def test_update_happy_create_fail_and_delete_fail(self) -> None:
        c = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "体检",
                "start": "2026-12-23T09:00:00+08:00",
                "end": "2026-12-23T10:00:00+08:00",
            },
        )
        self.assertIs(c["ok"], True)
        ev_id = c["event_id"]

        # Create phase fails -> old event untouched, reply says nothing changed
        self.ha.fail_create_status = 500
        uf = self.backend.execute(
            "calendar_manage",
            {
                "action": "update",
                "calendar": "family",
                "event_id": ev_id,
                "start": "2026-12-23T10:00:00+08:00",
                "end": "2026-12-23T11:00:00+08:00",
            },
        )
        self.ha.fail_create_status = None
        self.assertIs(uf["ok"], False)
        self.assertIn("没有改动", uf["error"])
        self._assert_zh_only(uf["error"])
        self.assertEqual(len(self.ha.list_raw_events("calendar.family_home")), 1)

        # Happy update (create new -> confirm -> delete old)
        u_ok = self.backend.execute(
            "calendar_manage",
            {
                "action": "update",
                "calendar": "family",
                "event_id": ev_id,
                "start": "2026-12-23T09:30:00+08:00",
                "end": "2026-12-23T10:30:00+08:00",
            },
        )
        self.assertIs(u_ok["ok"], True)
        self.assertNotIn("conflicts", u_ok)  # must not clash with itself
        self.assertEqual(u_ok["event_id"], ev_id)
        raw_after = self.ha.list_raw_events("calendar.family_home")
        self.assertEqual(len(raw_after), 1)
        self.assertEqual(raw_after[0]["start"]["dateTime"], "2026-12-23T09:30:00+08:00")

        # Delete phase fails -> both exist, reply says both exist
        self.ha.fail_delete_ws = {"code": "delete_failed", "message": "google error"}
        u_partial = self.backend.execute(
            "calendar_manage",
            {
                "action": "update",
                "calendar": "family",
                "event_id": ev_id,
                "start": "2026-12-23T15:00:00+08:00",
                "end": "2026-12-23T16:00:00+08:00",
            },
        )
        self.ha.fail_delete_ws = None
        self.assertIs(u_partial["ok"], False)
        self.assertEqual(u_partial["status"], "partial")
        self.assertIn("同时存在", u_partial["error"])
        self._assert_zh_only(u_partial["error"])
        self.assertEqual(len(self.ha.list_raw_events("calendar.family_home")), 2)

    def test_delete_backup_restore_and_short_ids_hide_real_uid(self) -> None:
        self.ha.seed_event(
            "calendar.family_home",
            {
                "uid": "manual_google_uid_secret_888",
                "summary": "手输的聚会",
                "start": {"dateTime": "2026-12-23T18:00:00+08:00"},
                "end": {"dateTime": "2026-12-23T19:00:00+08:00"},
            },
        )
        listed = self.backend.execute("calendar_manage", {"action": "list", "calendar": "family"})
        self.assertIs(listed["ok"], True)
        self.assertNotIn("manual_google_uid_secret_888", json.dumps(listed, ensure_ascii=False))
        short_id = listed["events"][0]["event_id"]
        self.assertTrue(short_id.startswith("ev_f"))

        d_res = self.backend.execute(
            "calendar_manage",
            {"action": "delete", "calendar": "family", "event_id": short_id},
        )
        self.assertIs(d_res["ok"], True)
        self.assertEqual(self.ha.list_raw_events("calendar.family_home"), [])
        self.assertNotIn("manual_google_uid_secret_888", json.dumps(d_res, ensure_ascii=False))

        listed_after_del = self.backend.execute("calendar_manage", {"action": "list", "calendar": "family"})
        self.assertEqual(listed_after_del["events"], [])
        self.assertEqual(len(listed_after_del["deleted"]), 1)
        self.assertEqual(listed_after_del["deleted"][0]["event_id"], short_id)
        self.assertNotIn("manual_google_uid_secret_888", json.dumps(listed_after_del, ensure_ascii=False))

        r_res = self.backend.execute(
            "calendar_manage",
            {"action": "restore", "calendar": "family", "event_id": short_id},
        )
        self.assertIs(r_res["ok"], True)
        self.assertEqual(len(self.ha.list_raw_events("calendar.family_home")), 1)
        self.assertEqual(self.ha.list_raw_events("calendar.family_home")[0]["summary"], "手输的聚会")

    def test_recurring_single_occurrence_vs_whole_series(self) -> None:
        self.ha.seed_event(
            "calendar.family_home",
            {
                "uid": "rec_series_uid_1",
                "recurrence_id": "20261223T010000Z",
                "rrule": "FREQ=WEEKLY;BYDAY=WE",
                "summary": "每周例会",
                "start": {"dateTime": "2026-12-23T09:00:00+08:00"},
                "end": {"dateTime": "2026-12-23T10:00:00+08:00"},
            },
        )
        self.ha.seed_event(
            "calendar.family_home",
            {
                "uid": "rec_series_uid_1",
                "recurrence_id": "20261230T010000Z",
                "rrule": "FREQ=WEEKLY;BYDAY=WE",
                "summary": "每周例会",
                "start": {"dateTime": "2026-12-30T09:00:00+08:00"},
                "end": {"dateTime": "2026-12-30T10:00:00+08:00"},
            },
        )
        self.ha.seed_event(
            "calendar.family_home",
            {
                "uid": "whole_series_uid_2",
                "rrule": "FREQ=DAILY",
                "summary": "每天吃药",
                "start": {"dateTime": "2026-12-24T08:00:00+08:00"},
                "end": {"dateTime": "2026-12-24T08:15:00+08:00"},
            },
        )

        listed = self.backend.execute("calendar_manage", {"action": "list", "calendar": "family"})
        self.assertIs(listed["ok"], True)
        self.assertNotIn("rec_series_uid_1", json.dumps(listed, ensure_ascii=False))
        self.assertNotIn("20261223T010000Z", json.dumps(listed, ensure_ascii=False))
        by_start = {e["start"]: e["event_id"] for e in listed["events"]}

        # Whole repeating series refused for both delete and update
        whole_id = by_start["2026-12-24T08:00:00+08:00"]
        for act in ("delete", "update"):
            ref_res = self.backend.execute(
                "calendar_manage",
                {"action": act, "calendar": "family", "event_id": whole_id, "title": "改系列"},
            )
            self.assertIs(ref_res["ok"], False)
            self.assertEqual(ref_res["status"], "denied")
            self.assertIn("整个重复系列", ref_res["error"])
            self._assert_zh_only(ref_res["error"])

        # Single occurrence delete removes ONLY that occurrence and never passes recurrence_range
        occ1_id = by_start["2026-12-23T09:00:00+08:00"]
        del_occ = self.backend.execute(
            "calendar_manage",
            {"action": "delete", "calendar": "family", "event_id": occ1_id},
        )
        self.assertIs(del_occ["ok"], True)
        last_ws = self.ha.delete_calls[-1]
        self.assertEqual(last_ws["recurrence_id"], "20261223T010000Z")
        self.assertNotIn("recurrence_range", last_ws)
        remaining_starts = [e["start"]["dateTime"] for e in self.ha.list_raw_events("calendar.family_home")]
        self.assertNotIn("2026-12-23T09:00:00+08:00", remaining_starts)
        self.assertIn("2026-12-30T09:00:00+08:00", remaining_starts)

    def test_clash_reported_and_still_created(self) -> None:
        r1 = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "原有安排",
                "start": "2026-12-23T14:00:00+08:00",
                "end": "2026-12-23T16:00:00+08:00",
            },
        )
        self.assertIs(r1["ok"], True)

        # Overlapping event: still created AND reported in conflicts
        r_clash = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "冲突的新安排",
                "start": "2026-12-23T15:00:00+08:00",
                "end": "2026-12-23T17:00:00+08:00",
            },
        )
        self.assertIs(r_clash["ok"], True)
        self.assertEqual(len(r_clash["conflicts"]), 1)
        self.assertEqual(r_clash["conflicts"][0]["title"], "原有安排")
        self.assertIn("重叠", r_clash["note"])

        # Back-to-back touching event: no clash
        r_touch = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "紧接着的安排",
                "start": "2026-12-23T17:00:00+08:00",
                "end": "2026-12-23T18:00:00+08:00",
            },
        )
        self.assertIs(r_touch["ok"], True)
        self.assertNotIn("conflicts", r_touch)
        self.assertEqual(len(self.ha.list_raw_events("calendar.family_home")), 3)

    def test_answer_lost_after_a_write_is_read_back(self) -> None:
        def losing(method: Any) -> Any:
            def call(*args: Any, **kwargs: Any) -> Any:
                method(*args, **kwargs)
                raise HAConnectionError("connection lost after the request was handled")
            return call

        event = {
            "calendar": "family", "title": "看牙医",
            "start": "2026-12-23T15:00:00+08:00", "end": "2026-12-23T16:00:00+08:00",
        }
        real_create, real_delete = self.client.create_calendar_event, self.client.delete_calendar_event
        self.client.create_calendar_event = losing(real_create)  # type: ignore[method-assign]
        self.client.delete_calendar_event = losing(real_delete)  # type: ignore[method-assign]
        made = self.backend.execute("calendar_manage", {"action": "create", **event})
        self.assertIs(made["ok"], True)
        self.assertRegex(made["event"]["when"], r"15:00 到 16:00$")
        moved = self.backend.execute(
            "calendar_manage",
            {"action": "update", "event_id": made["event_id"], **event, "end": "2026-12-23T17:00:00+08:00"},
        )
        self.assertIs(moved["ok"], True)
        gone = self.backend.execute("calendar_manage", {"action": "delete", "calendar": "family", "event_id": made["event_id"]})
        self.assertIs(gone["ok"], True)
        self.assertEqual(self.ha.events["calendar.family_home"], [])
        back = self.backend.execute("calendar_manage", {"action": "restore", "calendar": "family", "event_id": made["event_id"]})
        self.assertIs(back["ok"], True)
        self.assertEqual(len(self.ha.events["calendar.family_home"]), 1)

    def test_moving_only_the_start_keeps_the_length(self) -> None:
        made = self.backend.execute("calendar_manage", {
            "action": "create", "calendar": "personal", "title": "看牙医",
            "start": "2026-12-23T15:00:00+08:00", "end": "2026-12-23T16:30:00+08:00",
        })
        moved = self.backend.execute("calendar_manage", {
            "action": "update", "calendar": "personal", "event_id": made["event_id"], "start": "2026-12-23T17:00:00+08:00",
        })
        self.assertIs(moved["ok"], True)
        self.assertEqual(moved["event"]["end"], "2026-12-23T18:30:00+08:00")
        trip = self.backend.execute("calendar_manage", {
            "action": "create", "calendar": "personal", "title": "旅行", "all_day": True, "start": "2026-12-26", "end": "2026-12-28",
        })
        moved = self.backend.execute("calendar_manage", {
            "action": "update", "calendar": "personal", "event_id": trip["event_id"], "start": "2026-12-27",
        })
        self.assertEqual((moved["event"]["start"], moved["event"]["end"]), ("2026-12-27", "2026-12-29"))

    def test_midnight_to_the_last_minute_is_stored_as_whole_days(self) -> None:
        for end in ("2026-12-28T23:59:59+08:00", "2026-12-29T00:00:00+08:00"):
            made = self.backend.execute("calendar_manage", {
                "action": "create", "calendar": "personal", "title": "旅行", "start": "2026-12-26T00:00:00+08:00", "end": end,
            })
            self.assertIs(made["event"]["all_day"], True)
            self.assertEqual(made["event"]["end"], "2026-12-28")

    def test_unconfirmed_delete_keeps_the_copy(self) -> None:
        made = self.backend.execute("calendar_manage", {
            "action": "create", "calendar": "family", "title": "看牙医",
            "start": "2026-12-23T15:00:00+08:00", "end": "2026-12-23T16:00:00+08:00",
        })
        self.ha.silent_delete = True
        res = self.backend.execute("calendar_manage", {"action": "delete", "calendar": "family", "event_id": made["event_id"]})
        self.assertEqual(res["status"], "unconfirmed")
        self.assertIsNotNone(self.cal_store.get_deleted(made["event_id"], "family"))

    def test_spoken_span(self) -> None:
        now = datetime(2026, 12, 22, 10, 0, tzinfo=_TZ_PLUS8)
        for args, want in (
            (("2026-12-23T15:00:00+08:00", "2026-12-23T16:30:00+08:00", False), "明天 15:00 到 16:30"),
            (("2026-12-24", "2026-12-24", True), "后天全天"),
            (("2026-12-25", "2026-12-27", True), "12月25日（周五）到12月27日（周日）全天"),
            (("2026-12-22T23:00:00+08:00", "2026-12-23T01:00:00+08:00", False), "今天 23:00 到 明天 01:00"),
        ):
            self.assertEqual(spoken_span(*args, now), want)

    def test_failure_modes_plain_chinese_nothing_entered(self) -> None:
        # Unavailable calendar
        self.cal_store.set_family_calendar("calendar.offline_cal")
        r_off = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "离线测试",
                "start": "2026-12-23T10:00:00+08:00",
                "end": "2026-12-23T11:00:00+08:00",
            },
        )
        self.assertIs(r_off["ok"], False)
        self.assertIn("没有写入", r_off["error"])
        self._assert_zh_only(r_off["error"])

        # Read-only calendar (supported_features = 0)
        self.cal_store.set_family_calendar("calendar.readonly_holiday")
        r_ro = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "只读测试",
                "start": "2026-12-23T10:00:00+08:00",
                "end": "2026-12-23T11:00:00+08:00",
            },
        )
        self.assertIs(r_ro["ok"], False)
        self.assertIn("没有写入", r_ro["error"])
        self._assert_zh_only(r_ro["error"])

        # Back to writable calendar, inject HA 500
        self.cal_store.set_family_calendar("calendar.family_home")
        self.ha.fail_create_status = 500
        r_500 = self.backend.execute(
            "calendar_manage",
            {
                "action": "create",
                "calendar": "family",
                "title": "服务端失败",
                "start": "2026-12-23T10:00:00+08:00",
                "end": "2026-12-23T11:00:00+08:00",
            },
        )
        self.ha.fail_create_status = None
        self.assertIs(r_500["ok"], False)
        self.assertIn("没有写入", r_500["error"])
        self._assert_zh_only(r_500["error"])

        # Wrong token
        bad_client = HAClient(self.ha.base_url, "BAD_SECRET_TOKEN_XYZ", timeout=1.5)
        bad_svc = CalendarService(ha_client=bad_client, calendar_store=self.cal_store, backend=self.backend)
        r_auth = bad_svc.handle_calendar_manage(
            {
                "action": "create",
                "calendar": "family",
                "title": "错密钥",
                "start": "2026-12-23T10:00:00+08:00",
                "end": "2026-12-23T11:00:00+08:00",
            }
        )
        self.assertIs(r_auth["ok"], False)
        self.assertNotIn("BAD_SECRET_TOKEN_XYZ", json.dumps(r_auth))
        self.assertIn("没有写入", r_auth["error"])
        self._assert_zh_only(r_auth["error"])

        # Unreachable HA
        dead_client = HAClient(f"http://127.0.0.1:{_free_closed_port()}", _TEST_TOKEN, timeout=1.0)
        dead_svc = CalendarService(ha_client=dead_client, calendar_store=self.cal_store, backend=self.backend)
        r_down = dead_svc.handle_calendar_manage(
            {
                "action": "create",
                "calendar": "family",
                "title": "连不上",
                "start": "2026-12-23T10:00:00+08:00",
                "end": "2026-12-23T11:00:00+08:00",
            }
        )
        self.assertIs(r_down["ok"], False)
        self.assertIn("没有写入", r_down["error"])
        self._assert_zh_only(r_down["error"])


class TestCalendarInTheApp(unittest.TestCase):
    def test_app_runtime_registers_and_closes_calendar_store(self) -> None:
        ha = _FakeHACalendarServer()
        self.addCleanup(ha.close)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            db_path = data_dir / "butler.db"
            p, r, c = _seed_household(db_path)
            c.close()
            r.close()
            p.close()

            settings_no_ha = app.load_app_settings(
                env={
                    "WHATSAPP_HOOK_HMAC_KEY": "k1",
                    "BUTLER_DATA_DIR": str(data_dir),
                    "BUTLER_WEBHOOK_PORT": "0",
                },
                env_file=Path("nonexistent.env"),
            )
            rt0 = app.build_app_runtime(settings_no_ha)
            try:
                self.assertIsNone(rt0.calendar_store)
                rt0.server.controller.sandbox.caller = "阿明"
                res0 = rt0.server.controller.sandbox.execute(
                    "calendar_manage", {"action": "list", "calendar": "family"}
                )
                self.assertEqual(res0["status"], "not_available")
            finally:
                rt0.close()

            settings_ha = app.load_app_settings(
                env={
                    "WHATSAPP_HOOK_HMAC_KEY": "k1",
                    "BUTLER_DATA_DIR": str(data_dir),
                    "BUTLER_WEBHOOK_PORT": "0",
                    "HA_URL": ha.base_url,
                    "HA_TOKEN": _TEST_TOKEN,
                },
                env_file=Path("nonexistent.env"),
            )
            rt1 = app.build_app_runtime(settings_ha)
            try:
                self.assertIsNotNone(rt1.calendar_store)
                rt1.server.controller.sandbox.caller = "阿明"
                res1 = rt1.server.controller.sandbox.execute(
                    "calendar_manage", {"action": "list", "calendar": "family"}
                )
                self.assertIs(res1["ok"], True)
                self.assertEqual(res1["events"], [])
            finally:
                rt1.close()


if __name__ == "__main__":
    unittest.main()
