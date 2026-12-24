"""Comprehensive tests for Feature 3: real WhatsApp reminders and role permission table."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from butler import app
from butler.backend import LiveBackend
from butler.controller import RunTrace
from butler.identity import PeopleStore, PersonRegistry
from butler.message_store import MessageStore
from butler.permissions import TOOL_ACTIONS, PermissionStore
from butler.reminders import (
    TZ_PLUS8,
    ReminderScheduler,
    ReminderStore,
    format_iso_plus8,
    latest_occurrence_at_or_before,
    next_occurrence_after,
    register_reminder_tool,
)
from butler.voice import TranscriptResult
from butler.waha_adapter import WahaClient

_LATIN_RE = re.compile(r"[A-Za-z]")


def _dt(y: int, m: int, d: int, hh: int = 9, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, 0, tzinfo=TZ_PLUS8)


def _sign(raw_body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()


class _FakeClock:
    def __init__(self, start: datetime) -> None:
        self._lock = threading.Lock()
        self._now = start.astimezone(TZ_PLUS8)

    def __call__(self) -> datetime:
        with self._lock:
            return self._now

    def set(self, dt: datetime) -> None:
        with self._lock:
            self._now = dt.astimezone(TZ_PLUS8)

    def advance(self, **kwargs: Any) -> datetime:
        with self._lock:
            self._now = self._now + timedelta(**kwargs)
            return self._now


class _FakeWahaServer:
    """Real HTTP fake WAHA server supporting ok, HTTP 500 fail, and slow timeout."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sent: list[dict[str, Any]] = []
        self.attempts: int = 0
        self.mode: str = "ok"  # ok | fail | timeout
        self.timeout_delay: float = 0.6
        self.fail_chat_ids: set[str] = set()
        self.on_send_hook: Any = None

        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def _write_json(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path != "/api/sendText":
                    self._write_json(404, {"error": "not found"})
                    return
                chat_id = str(body.get("chatId") or "")
                text = str(body.get("text") or "")
                hook = None
                with parent.lock:
                    parent.attempts += 1
                    seq = parent.attempts
                    mode = parent.mode
                    delay = parent.timeout_delay
                    fail_chat = chat_id in parent.fail_chat_ids
                    hook = parent.on_send_hook
                if hook is not None:
                    hook(chat_id, text)
                if mode == "timeout":
                    time.sleep(delay)
                    try:
                        self._write_json(200, {"id": f"late_{seq}"})
                    except OSError:
                        pass
                    return
                if mode == "fail" or fail_chat:
                    self._write_json(500, {"error": "waha send failed"})
                    return
                wa_id = f"wa_rm_{seq}"
                arrived = datetime.now(TZ_PLUS8)
                with parent.lock:
                    parent.sent.append(
                        {
                            "chatId": chat_id,
                            "text": text,
                            "wa_msg_id": wa_id,
                            "arrived_at": arrived,
                            "arrived_monotonic": time.monotonic(),
                        }
                    )
                self._write_json(200, {"id": wa_id})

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


class _StubSTT:
    def transcribe_bytes(self, data: bytes, suffix: str = ".ogg") -> TranscriptResult:
        return TranscriptResult(
            text="测试",
            language="zh",
            language_probability=1.0,
            duration_s=0.5,
            latency_ms=1.0,
            model_name="stub",
        )


def _setup_household(db_path: Path) -> tuple[PeopleStore, PersonRegistry]:
    people = PeopleStore(db_path)
    people.add_person("p_owner", "主人甲", "owner")
    people.bind("601000000001@c.us", "p_owner")
    people.add_person("p_family", "家人乙", "family")
    people.bind("601000000002@c.us", "p_family")
    people.add_person("p_sec", "保安丙", "security")
    people.bind("601000000003@c.us", "p_sec")
    registry = PersonRegistry(people_store=people, sqlite_path=db_path)
    return people, registry


class TestReminderRecurrenceAndDelivery(unittest.TestCase):
    def _make_env(self, start: datetime, *, client_timeout: float = 3.0) -> dict[str, Any]:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db_path = Path(td.name) / "butler.db"
        clock = _FakeClock(start)
        waha = _FakeWahaServer()
        self.addCleanup(waha.close)
        people, registry = _setup_household(db_path)
        self.addCleanup(people.close)
        self.addCleanup(registry.close)
        perms = PermissionStore(db_path)
        self.addCleanup(perms.close)
        messages = MessageStore(db_path)
        self.addCleanup(messages.close)
        reminders = ReminderStore(db_path, now_fn=clock)
        self.addCleanup(reminders.close)
        backend = LiveBackend(
            caller="主人甲",
            chat_type="dm",
            chat_id="601000000001@c.us",
            person_registry=registry,
            permission_store=perms,
        )
        register_reminder_tool(backend, reminders)
        client = WahaClient(base_url=waha.base_url, api_key="k", session="default", timeout=client_timeout)
        scheduler = ReminderScheduler(
            reminder_store=reminders,
            waha_client=client,
            message_store=messages,
            now_fn=clock,
        )
        return {
            "db_path": db_path,
            "clock": clock,
            "waha": waha,
            "people": people,
            "registry": registry,
            "perms": perms,
            "messages": messages,
            "reminders": reminders,
            "backend": backend,
            "client": client,
            "scheduler": scheduler,
        }

    def test_single_daily_weekdays_biweekly_monthly_and_leap_year(self) -> None:
        # Start on Monday 2026-01-05 08:00 +08:00
        env = self._make_env(_dt(2026, 1, 5, 8, 0))
        backend: LiveBackend = env["backend"]
        clock: _FakeClock = env["clock"]
        sched: ReminderScheduler = env["scheduler"]
        waha: _FakeWahaServer = env["waha"]
        messages: MessageStore = env["messages"]

        # 1. Single reminder
        r_single = backend.execute(
            "reminder_manage",
            {"action": "create", "text": "吃早药", "at": "2026-01-05T09:00:00+08:00"},
        )
        self.assertIs(r_single["ok"], True)
        self.assertEqual(r_single["next_fire_at"], "2026-01-05T09:00:00+08:00")
        self.assertIs(r_single["repeats"], False)

        # Before due -> nothing sent
        clock.set(_dt(2026, 1, 5, 8, 59))
        self.assertEqual(sched.tick(), 0)
        self.assertEqual(waha.sent, [])

        # At due -> sent once and marked completed
        clock.set(_dt(2026, 1, 5, 9, 0))
        self.assertEqual(sched.tick(), 1)
        self.assertEqual(len(waha.sent), 1)
        self.assertEqual(waha.sent[0]["text"], "⏰ 时候到了：吃早药")
        self.assertEqual(waha.sent[0]["chatId"], "601000000001@c.us")
        outbox = messages.list_outbox()
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0]["status"], "sent")
        # Subsequent tick must not re-send
        clock.set(_dt(2026, 1, 5, 9, 1))
        self.assertEqual(sched.tick(), 0)
        self.assertEqual(len(waha.sent), 1)

        # 2. Daily reminder
        r_daily = backend.execute(
            "reminder_manage",
            {
                "action": "create",
                "text": "喝水",
                "at": "2026-01-06T10:00:00+08:00",
                "repeat": {"freq": "daily", "interval": 1},
            },
        )
        self.assertIs(r_daily["ok"], True)
        self.assertIs(r_daily["repeats"], True)
        clock.set(_dt(2026, 1, 6, 10, 0))
        self.assertEqual(sched.tick(), 1)
        # Deliver next occurrence late (10:15) -> next schedule must still be 10:00, no drift!
        clock.set(_dt(2026, 1, 7, 10, 15))
        self.assertEqual(sched.tick(), 1)
        self.assertIn("原定时间：2026-01-07 10:00", waha.sent[-1]["text"])
        row_daily = env["reminders"].get_reminder(r_daily["reminder_id"])
        self.assertEqual(row_daily["next_fire_at"], "2026-01-08T10:00:00+08:00")
        self.assertIs(backend.execute("reminder_manage", {"action": "cancel", "reminder_id": r_daily["reminder_id"]})["ok"], True)

        # 3. Monday to Friday
        r_wd = backend.execute(
            "reminder_manage",
            {
                "action": "create",
                "text": "打卡",
                "at": "2026-01-09T09:00:00+08:00",  # Friday
                "repeat": {"freq": "weekly", "interval": 1, "weekdays": ["mon", "tue", "wed", "thu", "fri"]},
            },
        )
        self.assertIs(r_wd["ok"], True)
        clock.set(_dt(2026, 1, 9, 9, 0))
        self.assertEqual(sched.tick(), 1)
        # Sat & Sun must not fire
        for day in (10, 11):
            clock.set(_dt(2026, 1, day, 9, 0))
            self.assertEqual(sched.tick(), 0)
        # Mon resumes
        clock.set(_dt(2026, 1, 12, 9, 0))
        self.assertEqual(sched.tick(), 1)
        self.assertEqual(waha.sent[-1]["text"], "⏰ 时候到了：打卡")
        self.assertIs(backend.execute("reminder_manage", {"action": "cancel", "reminder_id": r_wd["reminder_id"]})["ok"], True)

        # 4. Every second week (biweekly on Wednesday)
        r_bw = backend.execute(
            "reminder_manage",
            {
                "action": "create",
                "text": "换床单",
                "at": "2026-01-14T20:00:00+08:00",  # Wed
                "repeat": {"freq": "weekly", "interval": 2, "weekdays": ["wed"]},
            },
        )
        self.assertIs(r_bw["ok"], True)
        clock.set(_dt(2026, 1, 14, 20, 0))
        self.assertEqual(sched.tick(), 1)
        # Next week Wed (2026-01-21) must NOT fire
        clock.set(_dt(2026, 1, 21, 20, 0))
        self.assertEqual(sched.tick(), 0)
        # Two weeks later Wed (2026-01-28) MUST fire
        clock.set(_dt(2026, 1, 28, 20, 0))
        self.assertEqual(sched.tick(), 1)
        self.assertEqual(waha.sent[-1]["text"], "⏰ 时候到了：换床单")
        self.assertIs(backend.execute("reminder_manage", {"action": "cancel", "reminder_id": r_bw["reminder_id"]})["ok"], True)

        # 5. Monthly on the 25th
        r_m25 = backend.execute(
            "reminder_manage",
            {
                "action": "create",
                "text": "交房租",
                "at": "2026-02-25T10:00:00+08:00",
                "repeat": {"freq": "monthly", "interval": 1},
            },
        )
        self.assertIs(r_m25["ok"], True)
        clock.set(_dt(2026, 2, 25, 10, 0))
        self.assertEqual(sched.tick(), 1)
        row_m25 = env["reminders"].get_reminder(r_m25["reminder_id"])
        self.assertEqual(row_m25["next_fire_at"], "2026-03-25T10:00:00+08:00")
        self.assertIs(backend.execute("reminder_manage", {"action": "cancel", "reminder_id": r_m25["reminder_id"]})["ok"], True)

        # 6. Monthly on the 31st: Jan 31 -> Feb 28 -> Mar 31 -> Apr 30 -> May 31
        anchor_31 = _dt(2026, 1, 31, 21, 0)
        rule_m = {"freq": "monthly", "interval": 1}
        expected_31 = [
            _dt(2026, 2, 28, 21, 0),
            _dt(2026, 3, 31, 21, 0),
            _dt(2026, 4, 30, 21, 0),
            _dt(2026, 5, 31, 21, 0),
        ]
        prev = anchor_31
        for exp in expected_31:
            nxt = next_occurrence_after(anchor_31, rule_m, prev)
            self.assertEqual(nxt, exp)
            prev = exp
        # Even if Feb 28 fired late on Mar 1, March still returns to Mar 31!
        self.assertEqual(next_occurrence_after(anchor_31, rule_m, _dt(2026, 3, 1, 9, 0)), _dt(2026, 3, 31, 21, 0))
        # Leap year 2028: Feb 29 then returns to Mar 31
        self.assertEqual(next_occurrence_after(anchor_31, rule_m, _dt(2028, 1, 31, 21, 0)), _dt(2028, 2, 29, 21, 0))
        self.assertEqual(next_occurrence_after(anchor_31, rule_m, _dt(2028, 2, 29, 21, 0)), _dt(2028, 3, 31, 21, 0))

        # Verify through real store + scheduler for 31st across Feb -> Mar
        clock.set(_dt(2026, 1, 30, 12, 0))
        r_m31 = backend.execute(
            "reminder_manage",
            {
                "action": "create",
                "text": "月结对账",
                "at": "2026-01-31T21:00:00+08:00",
                "repeat": {"freq": "monthly", "interval": 1},
            },
        )
        self.assertIs(r_m31["ok"], True)
        clock.set(_dt(2026, 1, 31, 21, 0))
        self.assertEqual(sched.tick(), 1)
        self.assertEqual(env["reminders"].get_reminder(r_m31["reminder_id"])["next_fire_at"], "2026-02-28T21:00:00+08:00")
        clock.set(_dt(2026, 2, 28, 21, 0))
        self.assertEqual(sched.tick(), 1)
        self.assertEqual(env["reminders"].get_reminder(r_m31["reminder_id"])["next_fire_at"], "2026-03-31T21:00:00+08:00")

        # 7. Yearly on 29 February: 2028-02-29 -> 2029-02-28 -> 2030-02-28 -> 2031-02-28 -> 2032-02-29
        anchor_leap = _dt(2028, 2, 29, 12, 0)
        rule_y = {"freq": "yearly", "interval": 1}
        expected_y = [
            _dt(2029, 2, 28, 12, 0),
            _dt(2030, 2, 28, 12, 0),
            _dt(2031, 2, 28, 12, 0),
            _dt(2032, 2, 29, 12, 0),
        ]
        prev_y = anchor_leap
        for exp in expected_y:
            nxt = next_occurrence_after(anchor_leap, rule_y, prev_y)
            self.assertEqual(nxt, exp)
            prev_y = exp
        # latest_occurrence_at_or_before checks
        self.assertEqual(
            latest_occurrence_at_or_before(anchor_leap, rule_y, _dt(2032, 3, 1, 0, 0)),
            _dt(2032, 2, 29, 12, 0),
        )

    def test_restart_between_setting_and_firing(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db_path = Path(td.name) / "butler.db"
        clock = _FakeClock(_dt(2026, 12, 22, 10, 0))
        waha = _FakeWahaServer()
        self.addCleanup(waha.close)
        client = WahaClient(base_url=waha.base_url, api_key="k", session="default")

        # Phase 1: set reminder then close everything
        people1, reg1 = _setup_household(db_path)
        perms1 = PermissionStore(db_path)
        rem1 = ReminderStore(db_path, now_fn=clock)
        b1 = LiveBackend(
            caller="主人甲",
            chat_type="dm",
            chat_id="601000000001@c.us",
            person_registry=reg1,
            permission_store=perms1,
        )
        register_reminder_tool(b1, rem1)
        created = b1.execute(
            "reminder_manage",
            {"action": "create", "text": "重启后还要响", "at": "2026-12-22T10:30:00+08:00"},
        )
        self.assertIs(created["ok"], True)
        rem1.close()
        perms1.close()
        reg1.close()
        people1.close()

        # Phase 2: reopen from disk and fire
        clock.set(_dt(2026, 12, 22, 10, 30))
        people2 = PeopleStore(db_path)
        self.addCleanup(people2.close)
        reg2 = PersonRegistry(people_store=people2, sqlite_path=db_path)
        self.addCleanup(reg2.close)
        msg2 = MessageStore(db_path)
        self.addCleanup(msg2.close)
        rem2 = ReminderStore(db_path, now_fn=clock)
        self.addCleanup(rem2.close)
        sched2 = ReminderScheduler(
            reminder_store=rem2,
            waha_client=client,
            message_store=msg2,
            now_fn=clock,
        )
        self.assertEqual(sched2.tick(), 1)
        self.assertEqual(len(waha.sent), 1)
        self.assertEqual(waha.sent[0]["text"], "⏰ 时候到了：重启后还要响")

    def test_cancel_restore_past_time_and_same_minute_race(self) -> None:
        env = self._make_env(_dt(2026, 12, 22, 10, 0))
        backend: LiveBackend = env["backend"]
        clock: _FakeClock = env["clock"]
        sched: ReminderScheduler = env["scheduler"]
        waha: _FakeWahaServer = env["waha"]

        # Past time refused on create
        past_res = backend.execute(
            "reminder_manage",
            {"action": "create", "text": "过期了", "at": "2026-12-22T09:59:00+08:00"},
        )
        self.assertIs(past_res["ok"], False)
        self.assertIsNone(_LATIN_RE.search(past_res["error"]))
        self.assertIn("已经过去", past_res["error"])

        # Create single and repeating reminders
        r1 = backend.execute(
            "reminder_manage",
            {"action": "create", "text": "开会", "at": "2026-12-22T11:00:00+08:00"},
        )
        r2 = backend.execute(
            "reminder_manage",
            {
                "action": "create",
                "text": "吃维生素",
                "at": "2026-12-22T11:00:00+08:00",
                "repeat": {"freq": "daily", "interval": 1},
            },
        )
        self.assertIs(r1["ok"], True)
        self.assertIs(r2["ok"], True)

        # Cancel both
        self.assertIs(backend.execute("reminder_manage", {"action": "cancel", "reminder_id": r1["reminder_id"]})["ok"], True)
        self.assertIs(backend.execute("reminder_manage", {"action": "cancel", "reminder_id": r2["reminder_id"]})["ok"], True)

        # Restore future single succeeds
        rest_future = backend.execute("reminder_manage", {"action": "restore", "reminder_id": r1["reminder_id"]})
        self.assertIs(rest_future["ok"], True)
        self.assertEqual(rest_future["next_fire_at"], "2026-12-22T11:00:00+08:00")
        self.assertIs(rest_future["repeats"], False)

        # Cancel again, advance clock past 11:00
        self.assertIs(backend.execute("reminder_manage", {"action": "cancel", "reminder_id": r1["reminder_id"]})["ok"], True)
        clock.set(_dt(2026, 12, 22, 12, 0))

        # Restore past single MUST be refused
        rest_past_single = backend.execute("reminder_manage", {"action": "restore", "reminder_id": r1["reminder_id"]})
        self.assertIs(rest_past_single["ok"], False)
        self.assertIsNone(_LATIN_RE.search(rest_past_single["error"]))
        self.assertIn("已经过去", rest_past_single["error"])

        # Restore past repeating MUST move to next future time (tomorrow 11:00)
        rest_past_rep = backend.execute("reminder_manage", {"action": "restore", "reminder_id": r2["reminder_id"]})
        self.assertIs(rest_past_rep["ok"], True)
        self.assertEqual(rest_past_rep["next_fire_at"], "2026-12-23T11:00:00+08:00")
        self.assertIs(rest_past_rep["repeats"], True)

        # Cancelled reminder must not fire even if updated/cancelled in the same minute AFTER claim
        r3 = backend.execute(
            "reminder_manage",
            {"action": "create", "text": "同分钟取消", "at": "2026-12-22T12:05:00+08:00"},
        )
        self.assertIs(r3["ok"], True)
        clock.set(_dt(2026, 12, 22, 12, 5))
        orig_is_valid = env["reminders"].is_delivery_still_valid

        def _cancel_right_before_send(did: int, rid: str, dver: int) -> bool:
            if rid == r3["reminder_id"]:
                backend.execute("reminder_manage", {"action": "cancel", "reminder_id": rid})
            return orig_is_valid(did, rid, dver)

        env["reminders"].is_delivery_still_valid = _cancel_right_before_send
        try:
            self.assertEqual(sched.tick(), 0)
            self.assertEqual(waha.sent, [])
        finally:
            env["reminders"].is_delivery_still_valid = orig_is_valid

        # Same-minute update prevents old text from sending
        r4 = backend.execute(
            "reminder_manage",
            {"action": "create", "text": "旧内容", "at": "2026-12-22T12:10:00+08:00"},
        )
        self.assertIs(r4["ok"], True)
        clock.set(_dt(2026, 12, 22, 12, 10))
        claimed = env["reminders"].claim_due_deliveries(_dt(2026, 12, 22, 12, 10))
        self.assertEqual(len(claimed), 1)
        upd = backend.execute(
            "reminder_manage",
            {
                "action": "update",
                "reminder_id": r4["reminder_id"],
                "text": "新内容",
                "at": "2026-12-22T12:20:00+08:00",
            },
        )
        self.assertIs(upd["ok"], True)
        # Old claimed delivery is no longer valid
        self.assertFalse(
            env["reminders"].is_delivery_still_valid(
                claimed[0]["id"], claimed[0]["reminder_id"], claimed[0]["reminder_version"]
            )
        )
        # At 12:20 the NEW reminder fires
        clock.set(_dt(2026, 12, 22, 12, 20))
        self.assertEqual(sched.tick(), 1)
        self.assertEqual(len(waha.sent), 1)
        self.assertEqual(waha.sent[0]["text"], "⏰ 时候到了：新内容")

    def test_failure_retries_timeout_retries_once_and_crash_recovers(self) -> None:
        env = self._make_env(_dt(2026, 12, 22, 10, 0), client_timeout=0.2)
        backend: LiveBackend = env["backend"]
        clock: _FakeClock = env["clock"]
        sched: ReminderScheduler = env["scheduler"]
        waha: _FakeWahaServer = env["waha"]
        messages: MessageStore = env["messages"]

        # 1. Definite failure -> retried every minute until it succeeds
        r_fail = backend.execute(
            "reminder_manage",
            {"action": "create", "text": "失败重发", "at": "2026-12-22T10:05:00+08:00"},
        )
        self.assertIs(r_fail["ok"], True)
        waha.mode = "fail"
        clock.set(_dt(2026, 12, 22, 10, 5))
        self.assertEqual(sched.tick(), 0)
        clock.set(_dt(2026, 12, 22, 10, 6))
        self.assertEqual(sched.tick(), 0)
        self.assertEqual(waha.attempts, 2)
        # Recover on 10:07
        waha.mode = "ok"
        clock.set(_dt(2026, 12, 22, 10, 7))
        self.assertEqual(sched.tick(), 1)
        self.assertEqual(waha.attempts, 3)
        self.assertEqual(waha.sent[-1]["text"], "⏰ 这条迟了：失败重发（原定时间：2026-12-22 10:05）")
        outbox_statuses = [r["status"] for r in messages.list_outbox()]
        self.assertEqual(outbox_statuses, ["failed", "failed", "sent"])

        # 2. Timeout -> retried ONCE MORE ONLY (max 2 attempts total)
        waha.attempts = 0
        waha.mode = "timeout"
        waha.timeout_delay = 0.5
        r_to = backend.execute(
            "reminder_manage",
            {"action": "create", "text": "超时只重试一次", "at": "2026-12-22T10:20:00+08:00"},
        )
        self.assertIs(r_to["ok"], True)
        clock.set(_dt(2026, 12, 22, 10, 20))
        self.assertEqual(sched.tick(), 0)
        self.assertEqual(waha.attempts, 1)
        clock.set(_dt(2026, 12, 22, 10, 21))
        self.assertEqual(sched.tick(), 0)
        self.assertEqual(waha.attempts, 2)
        # Third minute MUST NOT try again!
        clock.set(_dt(2026, 12, 22, 10, 22))
        self.assertEqual(sched.tick(), 0)
        self.assertEqual(waha.attempts, 2)
        to_deliveries = env["reminders"].list_deliveries(r_to["reminder_id"])
        self.assertEqual(to_deliveries[0]["status"], "gave_up")

        # 3. Crash between claiming and recording -> startup recovery sends it!
        waha.mode = "ok"
        r_crash = backend.execute(
            "reminder_manage",
            {"action": "create", "text": "崩溃不丢", "at": "2026-12-22T10:30:00+08:00"},
        )
        self.assertIs(r_crash["ok"], True)
        clock.set(_dt(2026, 12, 22, 10, 30))
        # Claim without finishing (simulates process crash right before marking sent)
        claimed = env["reminders"].claim_due_deliveries(_dt(2026, 12, 22, 10, 30))
        self.assertEqual(len(claimed), 1)
        # Simulate restart recovery
        recovered = env["reminders"].recover_on_startup()
        self.assertEqual(recovered, 1)
        clock.set(_dt(2026, 12, 22, 10, 31))
        self.assertEqual(sched.tick(), 1)
        self.assertEqual(waha.sent[-1]["text"], "⏰ 这条迟了：崩溃不丢（原定时间：2026-12-22 10:30）")

    def test_corrupt_row_and_one_failed_send_do_not_stop_others(self) -> None:
        env = self._make_env(_dt(2026, 12, 22, 10, 0))
        backend: LiveBackend = env["backend"]
        clock: _FakeClock = env["clock"]
        sched: ReminderScheduler = env["scheduler"]
        waha: _FakeWahaServer = env["waha"]

        # Valid reminder for owner
        r_ok = backend.execute(
            "reminder_manage",
            {"action": "create", "text": "正常提醒", "at": "2026-12-22T10:05:00+08:00"},
        )
        self.assertIs(r_ok["ok"], True)

        # Reminder destined for failing chat
        backend_bad_chat = LiveBackend(
            caller="家人乙",
            chat_type="dm",
            chat_id="bad-chat@c.us",
            person_registry=env["registry"],
            permission_store=env["perms"],
        )
        register_reminder_tool(backend_bad_chat, env["reminders"])
        r_fail_chat = backend_bad_chat.execute(
            "reminder_manage",
            {"action": "create", "text": "会发送失败", "at": "2026-12-22T10:05:00+08:00"},
        )
        self.assertIs(r_fail_chat["ok"], True)
        waha.fail_chat_ids.add("bad-chat@c.us")

        # Insert a corrupt row directly into SQLite
        conn = sqlite3.connect(env["db_path"])
        try:
            conn.execute(
                """
                INSERT INTO reminders (
                    reminder_id, owner_person_id, owner_name, chat_id, text,
                    anchor_at, next_fire_at, next_fire_epoch,
                    repeat_freq, repeat_interval, repeat_weekdays,
                    status, version, created_at, updated_at
                )
                VALUES ('rm_corrupt', 'p_owner', '主人甲', '601000000001@c.us', '坏数据',
                        'NOT-A-DATE', 'NOT-A-DATE', 1, 'weekly', 1, '{bad-json',
                        'active', 1, 1.0, 1.0)
                """
            )
            conn.commit()
        finally:
            conn.close()

        clock.set(_dt(2026, 12, 22, 10, 5))
        with self.assertLogs("butler.reminders", level="ERROR"):
            sent_n = sched.tick()
        self.assertEqual(sent_n, 1)
        self.assertEqual(len(waha.sent), 1)
        self.assertEqual(waha.sent[0]["text"], "⏰ 时候到了：正常提醒")

    def test_downtime_missed_single_and_repeating_only_latest(self) -> None:
        env = self._make_env(_dt(2026, 12, 20, 8, 0))
        backend: LiveBackend = env["backend"]
        clock: _FakeClock = env["clock"]
        sched: ReminderScheduler = env["scheduler"]
        waha: _FakeWahaServer = env["waha"]

        r_single = backend.execute(
            "reminder_manage",
            {"action": "create", "text": "单次停机", "at": "2026-12-20T09:00:00+08:00"},
        )
        r_daily = backend.execute(
            "reminder_manage",
            {
                "action": "create",
                "text": "每日停机",
                "at": "2026-12-20T09:00:00+08:00",
                "repeat": {"freq": "daily", "interval": 1},
            },
        )
        self.assertIs(r_single["ok"], True)
        self.assertIs(r_daily["ok"], True)

        # Simulate 5 days of downtime -> restart at 2026-12-25 12:00
        clock.set(_dt(2026, 12, 25, 12, 0))
        self.assertEqual(sched.tick(), 2)
        self.assertEqual(len(waha.sent), 2)
        texts = [m["text"] for m in waha.sent]
        self.assertIn("⏰ 这条迟了：单次停机（原定时间：2026-12-20 09:00）", texts)
        self.assertIn("⏰ 这条迟了：每日停机（原定时间：2026-12-25 09:00）", texts)
        # Next fire for daily is cleanly tomorrow 09:00
        row_daily = env["reminders"].get_reminder(r_daily["reminder_id"])
        self.assertEqual(row_daily["next_fire_at"], "2026-12-26T09:00:00+08:00")

    def test_two_people_cannot_see_or_change_each_others_reminders(self) -> None:
        env = self._make_env(_dt(2026, 12, 22, 10, 0))
        group_chat = "120000009999@g.us"
        b_owner = LiveBackend(
            caller="主人甲",
            chat_type="group",
            chat_id=group_chat,
            person_registry=env["registry"],
            permission_store=env["perms"],
        )
        b_family = LiveBackend(
            caller="家人乙",
            chat_type="group",
            chat_id=group_chat,
            person_registry=env["registry"],
            permission_store=env["perms"],
        )
        register_reminder_tool(b_owner, env["reminders"])
        register_reminder_tool(b_family, env["reminders"])

        r_a = b_owner.execute(
            "reminder_manage",
            {"action": "create", "text": "甲的私密事", "at": "2026-12-22T11:00:00+08:00"},
        )
        r_b = b_family.execute(
            "reminder_manage",
            {"action": "create", "text": "乙的事", "at": "2026-12-22T11:00:00+08:00"},
        )
        self.assertIs(r_a["ok"], True)
        self.assertIs(r_b["ok"], True)

        # Listing only shows own reminders
        list_a = b_owner.execute("reminder_manage", {"action": "list"})
        list_b = b_family.execute("reminder_manage", {"action": "list"})
        self.assertEqual([r["reminder_id"] for r in list_a["reminders"]], [r_a["reminder_id"]])
        self.assertEqual([r["reminder_id"] for r in list_b["reminders"]], [r_b["reminder_id"]])

        # Family cannot update, cancel, or restore Owner's reminder; error matches nonexistent id
        err_missing = b_family.execute("reminder_manage", {"action": "cancel", "reminder_id": "rm_9999"})
        for act in ("update", "cancel", "restore"):
            args: dict[str, Any] = {"action": act, "reminder_id": r_a["reminder_id"]}
            if act == "update":
                args["text"] = "偷改"
            res = b_family.execute("reminder_manage", args)
            self.assertIs(res["ok"], False)
            self.assertEqual(res["error"], err_missing["error"])

        # Delivery goes back to the group chat where it was created
        env["clock"].set(_dt(2026, 12, 22, 11, 0))
        self.assertEqual(env["scheduler"].tick(), 2)
        self.assertTrue(all(m["chatId"] == group_chat for m in env["waha"].sent))

    def test_reminder_sends_while_model_handles_customer_message(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        data_dir = Path(td.name) / "data"
        ps = PeopleStore(data_dir / "butler.db")
        ps.add_person("p_owner", "主人甲", "owner")
        ps.bind("601000000001@c.us", "p_owner")
        ps.close()

        waha = _FakeWahaServer()
        self.addCleanup(waha.close)
        model_started = threading.Event()
        release_model = threading.Event()

        class _BlockingCtrl:
            def __init__(self) -> None:
                self.sandbox = LiveBackend()

            def run(self, goal: str, **kwargs: Any) -> RunTrace:
                model_started.set()
                release_model.wait(timeout=5.0)
                return RunTrace(mode="native", goal=goal, status="final_answer", final_output="慢回复完成")

        env_file = Path(td.name) / "empty.env"
        env_file.write_text("", encoding="utf-8")
        settings = app.load_app_settings(
            env={
                "BUTLER_DATA_DIR": str(data_dir),
                "BUTLER_WEBHOOK_PORT": "0",
                "WHATSAPP_HOOK_HMAC_KEY": "test-key",
            },
            env_file=env_file,
        )
        runtime = app.build_app_runtime(
            settings,
            waha_client=WahaClient(base_url=waha.base_url, api_key="k", session="default"),
            controller=_BlockingCtrl(),
            stt=_StubSTT(),
        )
        self.addCleanup(runtime.close)
        srv_thread = threading.Thread(target=runtime.server.serve_forever, daemon=True)
        srv_thread.start()
        self.addCleanup(runtime.server.shutdown)

        # Create a reminder that is already due 1 minute ago
        past_due = (datetime.now(TZ_PLUS8) - timedelta(minutes=1)).replace(second=0, microsecond=0)
        runtime.reminder_store.create_reminder(
            owner_person_id="p_owner",
            owner_name="主人甲",
            chat_id="601000000001@c.us",
            text="阻塞时也要发",
            anchor_at=past_due,
            next_fire_at=past_due,
            repeat={"freq": "none"},
        )

        # Trigger slow customer message
        port = runtime.server.server_address[1]
        payload = {
            "event": "message",
            "payload": {"id": "blk1", "from": "601000000001@c.us", "fromMe": False, "body": "你好"},
        }
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/waha/webhook",
            data=raw,
            headers={"Content-Type": "application/json", "X-Webhook-Hmac": _sign(raw, "test-key")},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)

        try:
            self.assertTrue(model_started.wait(timeout=3.0))
            # While model is STILL blocked, scheduler MUST deliver the reminder immediately!
            runtime.reminder_scheduler.start()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not waha.sent:
                time.sleep(0.05)
            self.assertEqual(len(waha.sent), 1)
            self.assertIn("阻塞时也要发", waha.sent[0]["text"])
        finally:
            release_model.set()
            runtime.reminder_scheduler.stop()


class TestPermissionTable(unittest.TestCase):
    def test_every_role_and_persistence(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db_path = Path(td.name) / "butler.db"
        people, registry = _setup_household(db_path)
        self.addCleanup(people.close)
        self.addCleanup(registry.close)
        perms = PermissionStore(db_path)

        def _make_backend(caller: str, with_registry: bool = True, with_perms: bool = True) -> LiveBackend:
            b = LiveBackend(
                caller=caller,
                chat_type="dm",
                chat_id="chat_1",
                person_registry=registry if with_registry else None,
                permission_store=perms if with_perms else None,
            )
            for tool_name in TOOL_ACTIONS:
                if tool_name not in b._handlers:
                    b.register(
                        tool_name,
                        lambda a, t=tool_name: {"ok": True, "tool": t},
                        mutates=False,
                    )
            return b

        def _actions_for(tool_name: str) -> list[str]:
            return list(TOOL_ACTIONS[tool_name]) or [""]

        b_owner = _make_backend("主人甲")
        b_family = _make_backend("家人乙")
        b_sec = _make_backend("保安丙")
        b_unknown = _make_backend("陌生人")
        b_exam = _make_backend("", with_registry=False, with_perms=False)

        for tool_name in TOOL_ACTIONS:
            for act in _actions_for(tool_name):
                args = {"action": act} if act else {}
                # owner: all allowed
                res_o = b_owner.execute(tool_name, args)
                self.assertNotEqual(res_o.get("status"), "no_permission", f"owner denied {tool_name}.{act}")
                # family: all allowed except changing permissions and blocking a visitor
                res_f = b_family.execute(tool_name, args)
                if tool_name == "access_manage" or act in ("block", "unblock"):
                    self.assertIs(res_f.get("ok"), False)
                    self.assertEqual(res_f.get("status"), "no_permission")
                    self.assertIsNone(_LATIN_RE.search(res_f["error"]))
                else:
                    self.assertNotEqual(res_f.get("status"), "no_permission", f"family denied {tool_name}.{act}")
                # security: nothing allowed
                res_s = b_sec.execute(tool_name, args)
                self.assertIs(res_s.get("ok"), False)
                self.assertEqual(res_s.get("status"), "no_permission")
                self.assertIsNone(_LATIN_RE.search(res_s["error"]))
                # unknown caller: nothing allowed
                res_u = b_unknown.execute(tool_name, args)
                self.assertIs(res_u.get("ok"), False)
                self.assertEqual(res_u.get("status"), "no_permission")
                # exam backend (no registry): unrestricted
                res_e = b_exam.execute(tool_name, args)
                self.assertNotEqual(res_e.get("status"), "no_permission", f"exam denied {tool_name}.{act}")

        # Verify DB persistence of permission modification (removing a row means no)
        self.assertTrue(perms.remove_permission("family", "reminder_manage", "cancel"))
        perms.close()

        perms2 = PermissionStore(db_path)
        self.addCleanup(perms2.close)
        b_family2 = LiveBackend(
            caller="家人乙",
            chat_type="dm",
            chat_id="chat_1",
            person_registry=registry,
            permission_store=perms2,
        )
        denied_after_reopen = b_family2.execute("reminder_manage", {"action": "cancel", "reminder_id": "rm_1"})
        self.assertIs(denied_after_reopen.get("ok"), False)
        self.assertEqual(denied_after_reopen.get("status"), "no_permission")
        self.assertIsNone(_LATIN_RE.search(denied_after_reopen["error"]))


class TestRealtimeAppDelivery(unittest.TestCase):
    def test_realtime_one_minute_reminder_arrives_once_in_right_minute(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            ps = PeopleStore(data_dir / "butler.db")
            ps.add_person("p_owner", "测试主人", "owner")
            ps.bind("601000000001@c.us", "p_owner")
            ps.close()

            waha = _FakeWahaServer()
            self.addCleanup(waha.close)

            now = datetime.now(TZ_PLUS8)
            offset_min = 2 if now.second >= 52 else 1
            target_dt = (now + timedelta(minutes=offset_min)).replace(second=0, microsecond=0)
            target_iso = format_iso_plus8(target_dt)
            reminder_text = "实时测试喝水"

            class _FakeRealtimeModelController:
                def __init__(self) -> None:
                    self.sandbox = LiveBackend()

                def run(self, goal: str, **kwargs: Any) -> RunTrace:
                    res = self.sandbox.execute(
                        "reminder_manage",
                        {"action": "create", "text": reminder_text, "at": target_iso},
                    )
                    reply = f"已设好提醒：{res.get('next_fire_at')}" if res.get("ok") else str(res.get("error"))
                    return RunTrace(
                        mode="native",
                        goal=goal,
                        status="final_answer",
                        final_output=reply,
                        tool_calls=[{"tool": "reminder_manage", "args": {"action": "create", "text": reminder_text, "at": target_iso}, "result": res}],
                    )

            env_file = Path(td) / "empty.env"
            env_file.write_text("", encoding="utf-8")
            settings = app.load_app_settings(
                env={
                    "BUTLER_DATA_DIR": str(data_dir),
                    "BUTLER_WEBHOOK_PORT": "0",
                    "WHATSAPP_HOOK_HMAC_KEY": "rt-hmac-key",
                },
                env_file=env_file,
            )

            # Use build_app_runtime to know port, then run via app.run_app
            stop_ev = threading.Event()
            port_holder: list[int] = []
            ready_ev = threading.Event()
            out_buf = io.StringIO()

            orig_build = app.build_app_runtime

            def _wrapped_build(*args: Any, **kwargs: Any) -> Any:
                rt = orig_build(*args, **kwargs)
                port_holder.append(rt.server.server_address[1])
                ready_ev.set()
                return rt

            def _run_app_thread() -> None:
                with redirect_stdout(out_buf):
                    app.run_app(
                        settings,
                        waha_client=WahaClient(base_url=waha.base_url, api_key="k", session="default"),
                        controller=_FakeRealtimeModelController(),
                        stt=_StubSTT(),
                        stop_event=stop_ev,
                    )

            app.build_app_runtime = _wrapped_build  # type: ignore[assignment]
            try:
                app_thread = threading.Thread(target=_run_app_thread, daemon=True)
                app_thread.start()
                self.assertTrue(ready_ev.wait(timeout=5.0))
                port = port_holder[0]

                # Send signed webhook to create the reminder
                payload = {
                    "event": "message",
                    "payload": {
                        "id": "rt_msg_1",
                        "from": "601000000001@c.us",
                        "fromMe": False,
                        "body": f"提醒我{reminder_text}",
                    },
                }
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/waha/webhook",
                    data=raw,
                    headers={"Content-Type": "application/json", "X-Webhook-Hmac": _sign(raw, "rt-hmac-key")},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    self.assertEqual(resp.status, 200)

                # Wait for the confirmation reply first
                deadline_reply = time.monotonic() + 5.0
                while time.monotonic() < deadline_reply:
                    with waha.lock:
                        if len(waha.sent) >= 1:
                            break
                    time.sleep(0.05)
                self.assertGreaterEqual(len(waha.sent), 1)
                self.assertIn("已设好提醒", waha.sent[0]["text"])

                # Wait in real time for the scheduled reminder to arrive
                expected_msg = f"⏰ 时候到了：{reminder_text}"
                wait_seconds = max(15.0, (target_dt - datetime.now(TZ_PLUS8)).total_seconds() + 10.0)
                deadline_rem = time.monotonic() + wait_seconds
                matched: list[dict[str, Any]] = []
                while time.monotonic() < deadline_rem:
                    with waha.lock:
                        matched = [m for m in waha.sent if m["text"].startswith("⏰ 时候到了：")]
                    if matched:
                        break
                    time.sleep(0.05)

                self.assertEqual(len(matched), 1, f"Expected reminder to arrive once, got: {matched}")
                arrived_at: datetime = matched[0]["arrived_at"]
                delay_s = (arrived_at - target_dt).total_seconds()
                print(
                    f"\nREALTIME_DELAY_SECONDS={delay_s:.3f} target={target_iso} arrived={arrived_at.isoformat()}",
                    file=sys.stderr,
                    flush=True,
                )

                self.assertEqual(matched[0]["text"], expected_msg)
                self.assertEqual(matched[0]["chatId"], "601000000001@c.us")
                self.assertEqual(
                    arrived_at.replace(second=0, microsecond=0),
                    target_dt,
                    f"Reminder arrived in wrong minute: {arrived_at} vs {target_dt}",
                )

                # Wait 3 more seconds to ensure no duplicate delivery
                time.sleep(3.0)
                with waha.lock:
                    matched_after = [m for m in waha.sent if m["text"].startswith("⏰ 时候到了：")]
                self.assertEqual(len(matched_after), 1)
            finally:
                app.build_app_runtime = orig_build  # type: ignore[assignment]
                stop_ev.set()
                app_thread.join(timeout=8.0)
                self.assertFalse(app_thread.is_alive())


if __name__ == "__main__":
    unittest.main()
