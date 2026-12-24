"""Proactive family notices for Butler (no LLM, deterministic rules).

Architecture references:
- Home Assistant Alert integration & Persistent Notifications: state-driven active/idle
  tracking, ignoring ``unavailable``/``unknown`` transitions, and stable occasion keys
  (equivalent to ``notification_id``) so restarts never re-send.
  https://www.home-assistant.io/integrations/alert/
  https://www.home-assistant.io/integrations/persistent_notification/
- Home Assistant WebSocket API (``subscribe_events`` -> ``state_changed``): immediate
  doorbell push with automatic reconnect and minute-tick safety net.
  https://developers.home-assistant.io/docs/api/websocket/
- Home Assistant Appliance Finished Blueprints: sustained post-finish duration while door
  stays shut (``door_shut_minutes``), reset on new cycle or door open.
- Butler transactional outbox & ``ReminderScheduler`` (``butler/message_store.py``,
  ``butler/reminders.py``): noticing writes durable outbox rows with validity windows, and
  one common flush step claims, sends, and records the shared outcome.
"""

from __future__ import annotations

import calendar
import json
import logging
import math
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any, Iterator

from . import notice_texts
from .calendars import CalendarStore, _normalize_ha_event
from .feedback import FeedbackStore
from .files import detect_expiry_dates
from .ha_client import HAAuthError, HAClient, HAConnectionError, HAError, HAInvalidResponseError, _SimpleWebSocket
from .history_store import ChatHistoryStore
from .home_devices import HomeDeviceRecord, can_access_device
from .identity import PeopleStore, PersonRecord, PersonRegistry
from .lists import ListStore
from .location import LocationStore, km_between as _km_between, position as _position
from .memories import MemoryStore
from .message_store import MessageStore
from .nightly import build_weekly_report, find_tidy_suggestions
from .reminders import TZ_PLUS8, ReminderStore, now_plus8, parse_iso_plus8
from .vault import VaultStore
from .waha_adapter import _extract_wa_msg_id, _is_timeout_exc, deliver
from .weather import WeatherService

logger = logging.getLogger(__name__)

DEFAULT_ROUND_SECONDS = 60.0

NOTICE_KINDS: tuple[str, ...] = (
    "morning",
    "appliance_done",
    "doorbell",
    "low_battery",
    "left_home_devices_on",
    "ha_unreachable",
    "birthday",
    "doc_expiry",
    "weekly_report",
    "nightly_tidy",
    "empty_room",
    "drum_clean",
    "lint_filter",
    "tomorrow",
    "event_soon",
    "shopping_leave",
    "shopping_month",
)
_NOTICE_KIND_SET = frozenset(NOTICE_KINDS)

NOTICE_LABELS_ZH: dict[str, str] = {
    "morning": "早报（07:00）",
    "appliance_done": "洗衣机/烘干机未开门",
    "doorbell": "门铃提醒",
    "low_battery": "低电量提醒",
    "left_home_devices_on": "全家出门设备未关",
    "ha_unreachable": "Home Assistant 断线/恢复",
    "birthday": "生日提醒",
    "doc_expiry": "证件到期提醒",
    "weekly_report": "每周管家汇报",
    "nightly_tidy": "夜间整理建议",
    "empty_room": "房间没人还开着电器",
    "drum_clean": "洗衣机滚筒该清洗了",
    "lint_filter": "烘干机滤网该清理了",
    "tomorrow": "晚上预告明天的安排",
    "event_soon": "行程开始前一小时",
    "shopping_leave": "出门时带上购物清单",
    "shopping_month": "月中月底采购提醒",
}

_HA_DEPENDENT_KINDS = frozenset(
    {"appliance_done", "doorbell", "low_battery", "left_home_devices_on", "ha_unreachable",
     "empty_room", "drum_clean", "lint_filter", "shopping_leave"}
)
# What the whole house can be told, once, in one group (the owner's choice, 2026-12-23).
HOUSE_KINDS: tuple[str, ...] = (
    "appliance_done", "low_battery", "left_home_devices_on", "ha_unreachable", "drum_clean", "lint_filter", "shopping_month"
)
_HOUSE = PersonRecord("house", "全家", "house")
# How long the minute's round waits for the restart command; one that takes longer goes on beside it.
_RESTART_WAIT_S = 1.0
_EMPTY_ROOM_HOURS = (dt_time(7, 0), dt_time(23, 30))
_EMPTY_ROOM_QUIET = timedelta(hours=3)
_EVENT_LEAD = timedelta(minutes=60)
_BIRTHDAY_DAYS = (14, 7, 3, 2, 1)  # the owner's choice, 2026-12-24
_BIRTHDAY_HOUR = 9
_SHOPPING_HOUR = 19  # the hour, the 15th and the last day of the month: as the family had it before
# Home Assistant's calendar trigger reads every 15 minutes; shorter here, because a plan's age is only known from when it was first read.
_CALENDAR_REREAD = timedelta(minutes=5)
_LEFT_FOR = timedelta(minutes=2)
# Found only later than this (the butler was off), somebody who left is no longer leaving.
_LEFT_IS_NEWS = timedelta(minutes=30)
_UNAVAILABLE_STATES = frozenset({"", "unknown", "unavailable"})
_DEVICE_OFF_STATES = frozenset({"", "off", "closed", "idle", "standby", "unavailable", "unknown"})
_RUNNING_STATES = frozenset({"on", "running", "washing", "drying", "active", "true"})
_STOPPED_STATES = frozenset({"off", "idle", "standby", "finished", "complete", "completed", "done", "false"})
_DOOR_OPEN_STATES = frozenset({"on", "open", "true"})
_DOOR_CLOSED_STATES = frozenset({"off", "closed", "false"})
_DOORBELL_PRESSED_STATES = frozenset({"on", "pressed", "ring", "ringing", "true"})


def _try_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _next_birthday(month_day: str, today: date) -> date:
    month, day = map(int, month_day.split("-"))
    for year in (today.year, today.year + 1):
        # Born on the 29th of February: the 28th in the other years.
        coming = date(year, month, min(day, calendar.monthrange(year, month)[1]))
        if coming >= today:
            break
    return coming


def _parse_ha_dt(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=TZ_PLUS8) if dt.tzinfo is None else dt.astimezone(TZ_PLUS8)


def _normalize_entity_entries(items: Sequence[Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            eid = item.strip().lower()
            name = eid
        elif isinstance(item, dict):
            eid = str(item.get("entity_id") or "").strip().lower()
            name = str(item.get("name") or item.get("label") or eid).strip()
        else:
            raise ValueError("实体设置格式不对。")
        if not eid or "." not in eid:
            raise ValueError(f"Home Assistant 实体编号格式不对：{eid}")
        if eid not in seen:
            seen.add(eid)
            out.append({"entity_id": eid, "name": name or eid})
    return out


def _message_key(message_id: str) -> str:
    """WAHA writes one message as "3EB0…" in replyTo and as "true_<chat>_3EB0…[_<sender>]" elsewhere."""
    parts = str(message_id or "").strip().split("_")
    return parts[2] if len(parts) >= 3 and parts[0] in ("true", "false") else "_".join(parts)


def _is_phone_battery(state: dict[str, Any], trackers: Sequence[str]) -> bool:
    """A phone's battery is named after its device_tracker."""
    name = str((state.get("attributes") or {}).get("friendly_name") or "")
    names = [n.lower().replace("_", " ") for n in (name, str(state.get("entity_id") or "").partition(".")[2])]
    return any(n.startswith(tracker) for n in names for tracker in trackers)


def _normalize_appliance_done(item: dict[str, Any]) -> dict[str, Any]:
    done, state = str(item.get("done_entity") or "").strip().lower(), str(item.get("done_state") or "").strip()
    signals: list[dict[str, Any]] = []
    for s in item.get("taken_when") or []:
        signal: dict[str, Any] = {"entity_id": str(s.get("entity_id") or "").strip().lower(), "state": str(s.get("state") or "").strip()}
        if s.get("minutes") is not None:
            signal["minutes"] = _try_float(s["minutes"])
            if signal["minutes"] is None or signal["minutes"] <= 0:
                raise ValueError("taken_when 的 minutes 必须是大于 0 的分钟数。")
        signals.append(signal)
    if "." not in done or not state or any("." not in s["entity_id"] or not s["state"] for s in signals):
        raise ValueError("家电配置需要有效的 done_entity、done_state 和 taken_when。")
    again = [_try_float(m) for m in item.get("again_minutes") or []]
    if any(m is None or m <= 0 for m in again):
        raise ValueError("again_minutes 必须是大于 0 的分钟数。")
    app_id = str(item.get("id") or done).strip().lower()
    return {
        "id": app_id, "name": str(item.get("name") or app_id).strip(), "done_entity": done, "done_state": state,
        "taken_when": signals, "again_minutes": sorted(again),
    }


def _normalize_appliances(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("家电配置必须是字典。")
        if item.get("done_entity"):
            entry = _normalize_appliance_done(item)
            if entry["id"] not in seen:
                seen.add(entry["id"])
                out.append(entry)
            continue
        run_eid = str(item.get("running_entity_id") or "").strip().lower()
        door_eid = str(item.get("door_entity_id") or "").strip().lower()
        if not run_eid or "." not in run_eid or not door_eid or "." not in door_eid:
            raise ValueError("家电配置需要有效的 running_entity_id 和 door_entity_id。")
        app_id = str(item.get("id") or run_eid).strip().lower()
        if app_id in seen:
            continue
        seen.add(app_id)
        name = str(item.get("name") or app_id).strip()
        entry: dict[str, Any] = {"id": app_id, "name": name, "running_entity_id": run_eid, "door_entity_id": door_eid}
        if item.get("power_above") is not None:
            pwr = _try_float(item["power_above"])
            if pwr is None or pwr < 0:
                raise ValueError(f"{name} 的功率门槛必须是非负数字。")
            entry["power_above"] = pwr
        out.append(entry)
    return out


class NoticeStore:
    """SQLite store for notice preferences, settings, occasion state, and durable outbox."""

    def __init__(self, db_path: str | Path = ":memory:", *, now_fn: Callable[[], datetime] | None = None) -> None:
        self.db_path = str(db_path)
        self._now_fn = now_fn
        self._lock = threading.Lock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        conn = self._conn_or_raise()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS notice_person_prefs (
                person_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0, 1)),
                updated_at REAL NOT NULL,
                PRIMARY KEY (person_id, kind)
            );

            CREATE TABLE IF NOT EXISTS notice_settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS notice_occasions (
                scope_key TEXT PRIMARY KEY,
                active INTEGER NOT NULL DEFAULT 0 CHECK(active IN (0, 1)),
                since_iso TEXT NOT NULL DEFAULT '',
                episode INTEGER NOT NULL DEFAULT 0,
                meta_json TEXT NOT NULL DEFAULT '{}',
                updated_at REAL NOT NULL
            );
            """
        )
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(notice_deliveries)").fetchall()}
        if not cols:
            conn.execute(self._deliveries_ddl("notice_deliveries"))
        elif "valid_until_iso" not in cols or "bundle_key" not in cols:
            conn.executescript(
                f"""
                {self._deliveries_ddl("notice_deliveries_v2")}
                INSERT INTO notice_deliveries_v2 (
                    occasion_key, person_id, kind, chat_id, text,
                    status, outbox_id, error_detail, valid_until_iso, bundle_key,
                    created_at, updated_at
                )
                SELECT occasion_key, person_id, kind, chat_id, text,
                       status, outbox_id, error_detail, '', '', created_at, updated_at
                FROM notice_deliveries;
                DROP TABLE notice_deliveries;
                ALTER TABLE notice_deliveries_v2 RENAME TO notice_deliveries;
                """
            )
        # Rain was a notice until 2026-12-23; what a database still holds of it must not be sent.
        conn.executescript(
            "DELETE FROM notice_person_prefs WHERE kind = 'rain';"
            "DELETE FROM notice_deliveries WHERE kind = 'rain' AND status IN ('pending', 'failed');"
            "DELETE FROM notice_settings WHERE key = 'rain_ahead_hours';"
        )

    @staticmethod
    def _deliveries_ddl(table_name: str) -> str:
        return f"""
            CREATE TABLE IF NOT EXISTS {table_name} (
                occasion_key TEXT NOT NULL,
                person_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                text TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending', 'claiming', 'sent', 'failed', 'unconfirmed')),
                outbox_id INTEGER,
                error_detail TEXT NOT NULL DEFAULT '',
                valid_until_iso TEXT NOT NULL DEFAULT '',
                bundle_key TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (occasion_key, person_id)
            );
        """

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("通知数据库已经关闭。")
        return self._conn

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn_or_raise()
        delay = 0.01
        for attempt in range(15):
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                low = str(exc).lower()
                if ("locked" in low or "busy" in low) and attempt < 14:
                    time.sleep(delay)
                    delay = min(delay * 1.3, 0.05)
                    continue
                raise
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def now(self) -> datetime:
        return now_plus8(self._now_fn)

    # --- Per-person preferences ---

    def is_enabled(self, person_id: str, kind: str) -> bool:
        if kind not in _NOTICE_KIND_SET:
            raise ValueError(f"未知通知类型：{kind}")
        with self._lock:
            row = self._conn_or_raise().execute(
                "SELECT enabled FROM notice_person_prefs WHERE person_id = ? AND kind = ?",
                (str(person_id or "").strip(), kind),
            ).fetchone()
            return bool(row and int(row["enabled"]) == 1)

    def set_person_notice(self, person_id: str, kind: str, enabled: bool) -> None:
        if kind not in _NOTICE_KIND_SET:
            raise ValueError(f"未知通知类型：{kind}")
        pid = str(person_id or "").strip()
        if not pid:
            raise ValueError("person_id 不能为空。")
        if kind == "lint_filter" and enabled and not self.is_enabled(pid, kind):
            self.set_setting(f"lint_since:{pid}", self.now().isoformat(timespec="seconds"))
        ts = time.time()
        with self._lock, self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO notice_person_prefs (person_id, kind, enabled, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(person_id, kind) DO UPDATE SET enabled = excluded.enabled, updated_at = excluded.updated_at
                """,
                (pid, kind, 1 if enabled else 0, ts),
            )
            if kind == "weekly_report":
                if enabled:
                    since_key = f"weekly_enabled_since:{pid}"
                    existing_since = conn.execute("SELECT value_json FROM notice_settings WHERE key = ?", (since_key,)).fetchone()
                    if existing_since is None:
                        conn.execute(
                            "INSERT INTO notice_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                            (since_key, json.dumps(self.now().isoformat(timespec="seconds")), ts),
                        )
                else:
                    conn.execute("DELETE FROM notice_settings WHERE key = ?", (f"weekly_enabled_since:{pid}",))
            if not enabled:
                kinds_to_drop = ("morning", "morning_followup") if kind == "morning" else (kind,)
                marks = ",".join("?" for _ in kinds_to_drop)
                conn.execute(
                    f"DELETE FROM notice_deliveries WHERE person_id = ? AND kind IN ({marks}) AND status IN ('pending', 'failed')",
                    (pid, *kinds_to_drop),
                )

    def enabled_people_for(self, kind: str, members: Sequence[PersonRecord]) -> list[PersonRecord]:
        if kind not in _NOTICE_KIND_SET:
            raise ValueError(f"未知通知类型：{kind}")
        with self._lock:
            rows = self._conn_or_raise().execute(
                "SELECT person_id FROM notice_person_prefs WHERE kind = ? AND enabled = 1",
                (kind,),
            ).fetchall()
            enabled_ids = {str(r["person_id"]) for r in rows}
        return [m for m in members if m.role in ("owner", "family") and m.person_id in enabled_ids]

    # --- The whole house, one group ---

    @property
    def house_group(self) -> str:
        return str(self.get_setting("house_group", "") or "")

    @house_group.setter
    def house_group(self, chat_id: str) -> None:
        chat = str(chat_id or "").strip()
        if chat and not chat.endswith("@g.us"):
            raise ValueError(f"群编号必须以 @g.us 结尾：{chat}")
        self.set_setting("house_group", chat)

    def house_enabled(self, kind: str) -> bool:
        return kind in (self.get_setting("house_notices", []) or [])

    def set_house_notice(self, kind: str, enabled: bool) -> None:
        if kind not in HOUSE_KINDS:
            raise ValueError(f"这种通知不能发给全家：{kind}")
        if kind == "lint_filter" and enabled and not self.house_enabled(kind):
            self.set_setting(f"lint_since:{_HOUSE.person_id}", self.now().isoformat(timespec="seconds"))
        kinds = set(self.get_setting("house_notices", []) or []) - {kind}
        self.set_setting("house_notices", sorted(kinds | {kind} if enabled else kinds))

    @property
    def away_km(self) -> float | None:
        return _try_float(self.get_setting("away_km", None))

    @away_km.setter
    def away_km(self, value: float | None) -> None:
        self._set_num("away_km", value, check=lambda x: x > 0, err="离家公里数必须大于 0。")

    @property
    def reactions_heard(self) -> bool:
        """Whether WAHA sends message.reaction, so that a reaction to a notice reaches the butler."""
        return self.get_setting("reactions_heard", False) is True

    @reactions_heard.setter
    def reactions_heard(self, on: bool) -> None:
        self.set_setting("reactions_heard", bool(on))

    # --- Settings (no invented defaults) ---

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn_or_raise().execute("SELECT value_json FROM notice_settings WHERE key = ?", (key,)).fetchone()
            return json.loads(str(row["value_json"])) if row is not None else default

    def set_setting(self, key: str, value: Any) -> None:
        ts = time.time()
        raw = json.dumps(value, ensure_ascii=False)
        with self._lock, self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO notice_settings (key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (key, raw, ts),
            )

    def delete_setting(self, key: str) -> None:
        with self._lock, self._write_tx() as conn:
            conn.execute("DELETE FROM notice_settings WHERE key = ?", (key,))

    def _set_num(self, key: str, value: float | None, *, check: Callable[[float], bool], err: str) -> None:
        if value is None:
            self.delete_setting(key)
            return
        num = _try_float(value)
        if num is None or not check(num):
            raise ValueError(err)
        self.set_setting(key, num)

    @property
    def weather_entity_id(self) -> str:
        return str(self.get_setting("weather_entity_id", "") or "").strip()

    @weather_entity_id.setter
    def weather_entity_id(self, entity_id: str) -> None:
        eid = str(entity_id or "").strip().lower()
        if eid and "." not in eid:
            raise ValueError(f"天气实体编号格式不对：{eid}")
        self.set_setting("weather_entity_id", eid)

    @property
    def appliances(self) -> list[dict[str, Any]]:
        val = self.get_setting("appliances", [])
        return list(val) if isinstance(val, list) else []

    @appliances.setter
    def appliances(self, items: Sequence[dict[str, Any]]) -> None:
        self.set_setting("appliances", _normalize_appliances(items))

    @property
    def door_shut_minutes(self) -> float | None:
        return _try_float(self.get_setting("door_shut_minutes", None))

    @door_shut_minutes.setter
    def door_shut_minutes(self, value: float | None) -> None:
        self._set_num("door_shut_minutes", value, check=lambda x: x >= 0, err="关门等待分钟数必须是非负数字。")

    @property
    def doorbell_entities(self) -> list[dict[str, str]]:
        val = self.get_setting("doorbell_entities", [])
        return list(val) if isinstance(val, list) else []

    @doorbell_entities.setter
    def doorbell_entities(self, items: Sequence[Any]) -> None:
        self.set_setting("doorbell_entities", _normalize_entity_entries(items))

    @property
    def battery_entities(self) -> list[dict[str, str]] | str:
        """The chosen ones, or "all": every battery sensor there is at that moment."""
        val = self.get_setting("battery_entities", [])
        return val if val == "all" else list(val) if isinstance(val, list) else []

    @battery_entities.setter
    def battery_entities(self, items: Sequence[Any] | str) -> None:
        self.set_setting("battery_entities", "all" if items == "all" else _normalize_entity_entries(items))

    @property
    def battery_low_pct(self) -> float | None:
        return _try_float(self.get_setting("battery_low_pct", None))

    @battery_low_pct.setter
    def battery_low_pct(self, value: float | None) -> None:
        self._set_num("battery_low_pct", value, check=lambda x: 0 <= x <= 100, err="低电量门槛必须在 0 到 100 之间。")

    @property
    def battery_ok_pct(self) -> float | None:
        return _try_float(self.get_setting("battery_ok_pct", None))

    @battery_ok_pct.setter
    def battery_ok_pct(self, value: float | None) -> None:
        self._set_num("battery_ok_pct", value, check=lambda x: 0 <= x <= 100, err="恢复电量门槛必须在 0 到 100 之间。")

    @property
    def watched_device_entities(self) -> list[dict[str, str]]:
        val = self.get_setting("watched_device_entities", [])
        return list(val) if isinstance(val, list) else []

    @watched_device_entities.setter
    def watched_device_entities(self, items: Sequence[Any]) -> None:
        self.set_setting("watched_device_entities", _normalize_entity_entries(items))

    @property
    def away_minutes(self) -> float | None:
        return _try_float(self.get_setting("away_minutes", None))

    @away_minutes.setter
    def away_minutes(self, value: float | None) -> None:
        self._set_num("away_minutes", value, check=lambda x: x >= 0, err="离家等待分钟数必须是非负数字。")

    @property
    def ha_down_minutes(self) -> float | None:
        return _try_float(self.get_setting("ha_down_minutes", None))

    @ha_down_minutes.setter
    def ha_down_minutes(self, value: float | None) -> None:
        self._set_num("ha_down_minutes", value, check=lambda x: x >= 0, err="Home Assistant 断线等待分钟数必须是非负数字。")

    @property
    def weekly_report_at(self) -> tuple[int, int, int] | None:
        val = self.get_setting("weekly_report_at", None)
        return (int(val[0]), int(val[1]), int(val[2])) if isinstance(val, (list, tuple)) and len(val) == 3 else None

    @weekly_report_at.setter
    def weekly_report_at(self, spec: tuple[int, int, int] | None) -> None:
        if spec is None:
            self.delete_setting("weekly_report_at")
            return
        w, h, m = int(spec[0]), int(spec[1]), int(spec[2])
        if not (0 <= w <= 6 and 0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError("每周汇报时间格式不对（星期 0-6，时 0-23，分 0-59）。")
        self.set_setting("weekly_report_at", [w, h, m])

    @property
    def nightly_tidy_at(self) -> tuple[int, int] | None:
        val = self.get_setting("nightly_tidy_at", None)
        return (int(val[0]), int(val[1])) if isinstance(val, (list, tuple)) and len(val) == 2 else None

    @nightly_tidy_at.setter
    def nightly_tidy_at(self, spec: tuple[int, int] | None) -> None:
        if spec is None:
            self.delete_setting("nightly_tidy_at")
            return
        h, m = int(spec[0]), int(spec[1])
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError("夜间整理时间格式不对（时 0-23，分 0-59）。")
        self.set_setting("nightly_tidy_at", [h, m])

    @property
    def empty_rooms(self) -> list[dict[str, Any]]:
        val = self.get_setting("empty_rooms", [])
        return list(val) if isinstance(val, list) else []

    @empty_rooms.setter
    def empty_rooms(self, items: Sequence[dict[str, Any]]) -> None:
        out: dict[str, dict[str, Any]] = {}
        for item in items:
            room, sensor = str(item.get("room") or "").strip(), str(item.get("sensor") or "").strip().lower()
            minutes = _try_float(item.get("minutes", 20))
            if not room or not sensor.startswith("binary_sensor.") or minutes is None or minutes <= 0:
                raise ValueError("空房间设置要有房间名、binary_sensor. 开头的人体传感器和大于 0 的分钟数。")
            out[room] = {"room": room, "sensor": sensor, "minutes": minutes}
        self.set_setting("empty_rooms", list(out.values()))

    @property
    def drum_clean(self) -> dict[str, Any] | None:
        return self.get_setting("drum_clean", None)

    @drum_clean.setter
    def drum_clean(self, spec: dict[str, Any] | None) -> None:
        if spec is None:
            self.delete_setting("drum_clean")
            return
        eid, at = str(spec.get("entity_id") or "").strip().lower(), _try_float(spec.get("at"))
        if "." not in eid or at is None or at <= 0:
            raise ValueError("滚筒清洁要有计数实体和大于 0 的次数。")
        self.set_setting("drum_clean", {"entity_id": eid, "at": at})

    @property
    def lint_filter_at(self) -> tuple[int, int, int] | None:
        val = self.get_setting("lint_filter_at", None)
        return (int(val[0]), int(val[1]), int(val[2])) if isinstance(val, (list, tuple)) and len(val) == 3 else None

    @lint_filter_at.setter
    def lint_filter_at(self, spec: tuple[int, int, int] | None) -> None:
        if spec is None:
            self.delete_setting("lint_filter_at")
            return
        w, h, m = int(spec[0]), int(spec[1]), int(spec[2])
        if not (0 <= w <= 6 and 0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError("滤网提醒时间格式不对（星期 0-6，时 0-23，分 0-59）。")
        self.set_setting("lint_filter_at", [w, h, m])
        self.delete_setting("lint_filter_runs")

    @property
    def lint_filter_runs(self) -> dict[str, Any] | None:
        """After how many times the dryer was done: entity_id, state, runs. Instead of lint_filter_at."""
        val = self.get_setting("lint_filter_runs", None)
        return dict(val) if isinstance(val, dict) else None

    @lint_filter_runs.setter
    def lint_filter_runs(self, spec: dict[str, Any]) -> None:
        eid, state, runs = str(spec["entity_id"]).strip().lower(), str(spec["state"]).strip(), int(spec["runs"])
        if "." not in eid or not state or runs < 1:
            raise ValueError("滤网提醒需要烘干机的状态实体、完成时的状态和次数（至少 1）。")
        self.set_setting("lint_filter_runs", {"entity_id": eid, "state": state, "runs": runs})
        self.delete_setting("lint_filter_at")

    @property
    def tomorrow_at(self) -> tuple[int, int]:
        val = self.get_setting("tomorrow_at", None)
        return (int(val[0]), int(val[1])) if isinstance(val, (list, tuple)) and len(val) == 2 else (21, 0)

    @tomorrow_at.setter
    def tomorrow_at(self, spec: tuple[int, int]) -> None:
        h, m = int(spec[0]), int(spec[1])
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError("明天安排的时间格式不对（时 0-23，分 0-59）。")
        self.set_setting("tomorrow_at", [h, m])

    # --- Unified occasion state tracker ---

    def get_occasion(self, scope_key: str) -> tuple[bool, str, int, dict[str, Any]]:
        with self._lock:
            row = self._conn_or_raise().execute(
                "SELECT active, since_iso, episode, meta_json FROM notice_occasions WHERE scope_key = ?",
                (scope_key,),
            ).fetchone()
            if row is None:
                return False, "", 0, {}
            meta = json.loads(str(row["meta_json"]))
            return bool(row["active"]), str(row["since_iso"]), int(row["episode"]), (
                dict(meta) if isinstance(meta, dict) else {}
            )

    def save_occasion(self, scope_key: str, *, active: bool, since_iso: str, episode: int, meta: dict[str, Any]) -> None:
        ts = time.time()
        raw_meta = json.dumps(meta, ensure_ascii=False)
        with self._lock, self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO notice_occasions (scope_key, active, since_iso, episode, meta_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    active = excluded.active,
                    since_iso = excluded.since_iso,
                    episode = excluded.episode,
                    meta_json = excluded.meta_json,
                    updated_at = excluded.updated_at
                """,
                (scope_key, 1 if active else 0, since_iso, episode, raw_meta, ts),
            )

    def track_occasion(
        self,
        scope_key: str,
        *,
        is_true: bool | None,
        is_clear: bool,
        now: datetime,
        hold_minutes: float = 0.0,
        since_override: datetime | None = None,
        meta_update: dict[str, Any] | None = None,
    ) -> tuple[bool, bool, int, dict[str, Any]]:
        """Update one condition's occasion state and return (was_active, active, episode, meta)."""
        was_active, since_iso, episode, meta = self.get_occasion(scope_key)
        if is_true is None:
            return was_active, was_active, episode, meta

        new_meta = dict(meta)
        if meta_update:
            new_meta.update(meta_update)
        active, new_since = was_active, since_iso

        if is_true:
            if new_since:
                since_dt = _parse_ha_dt(new_since) or now
            else:
                since_dt = since_override if (since_override is not None and since_override <= now) else now
                new_since = since_dt.isoformat(timespec="seconds")
            if (now - since_dt).total_seconds() / 60.0 >= hold_minutes and not active:
                active = True
                episode += 1
        elif is_clear:
            active, new_since = False, ""
        elif not active:
            new_since = ""

        if active != was_active or new_since != since_iso or new_meta != meta or meta_update:
            self.save_occasion(scope_key, active=active, since_iso=new_since, episode=episode, meta=new_meta)
        return was_active, active, episode, new_meta

    def record_doorbell_event(self, scope_key: str, *, field: str, ts_raw: str, is_pressed: bool | None = None) -> tuple[bool, int]:
        """Atomically record a doorbell timestamp if newer; returns (should_ring, episode)."""
        ts_dt = _parse_ha_dt(ts_raw)
        with self._lock, self._write_tx() as conn:
            row = conn.execute(
                "SELECT episode, meta_json FROM notice_occasions WHERE scope_key = ?",
                (scope_key,),
            ).fetchone()
            episode = int(row["episode"]) if row is not None else 0
            meta = json.loads(str(row["meta_json"])) if row is not None else {}
            if not isinstance(meta, dict):
                meta = {}
            prev_raw = str(meta.get(field) or "")
            prev_dt = _parse_ha_dt(prev_raw)
            if ts_dt is not None and prev_dt is not None and ts_dt < prev_dt:
                return False, episode

            if is_pressed is None:  # event.* entity
                changed = ts_raw != prev_raw
                if changed:
                    episode += 1
                new_meta = {**meta, field: ts_raw}
                active_val = 0
            else:
                was_pressed = bool(meta.get("was_pressed", False))
                changed = (is_pressed and not was_pressed) or (
                    not is_pressed and not was_pressed and bool(ts_raw) and bool(prev_raw) and ts_raw != prev_raw
                )
                if changed:
                    episode += 1
                new_meta = {**meta, "was_pressed": is_pressed, field: ts_raw or prev_raw}
                active_val = 1 if is_pressed else 0

            conn.execute(
                """
                INSERT INTO notice_occasions (scope_key, active, since_iso, episode, meta_json, updated_at)
                VALUES (?, ?, '', ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    active = excluded.active, episode = excluded.episode,
                    meta_json = excluded.meta_json, updated_at = excluded.updated_at
                """,
                (scope_key, active_val, episode, json.dumps(new_meta, ensure_ascii=False), time.time()),
            )
            return changed, episode

    # --- Durable outbox / delivery claim & shared outcomes ---

    def enqueue_delivery(
        self,
        occasion_key: str,
        *,
        kind: str,
        person_id: str,
        chat_id: str,
        text: str,
        valid_until: datetime | None = None,
        bundle_key: str = "",
    ) -> None:
        """Write an unsent occasion to the outbox without touching already sent/unconfirmed rows."""
        if not chat_id or not text.strip():
            return
        ts = time.time()
        vu_iso = valid_until.isoformat(timespec="seconds") if valid_until is not None else ""
        with self._lock, self._write_tx() as conn:
            row = conn.execute(
                "SELECT status FROM notice_deliveries WHERE occasion_key = ? AND person_id = ?",
                (occasion_key, person_id),
            ).fetchone()
            if row is not None:
                if str(row["status"]) not in ("pending", "failed"):
                    return
                conn.execute(
                    """
                    UPDATE notice_deliveries
                    SET kind = ?, chat_id = ?, text = ?, valid_until_iso = ?, bundle_key = ?, updated_at = ?
                    WHERE occasion_key = ? AND person_id = ?
                    """,
                    (kind, chat_id, text, vu_iso, bundle_key, ts, occasion_key, person_id),
                )
                return
            conn.execute(
                """
                INSERT INTO notice_deliveries (
                    occasion_key, person_id, kind, chat_id, text,
                    status, outbox_id, error_detail, valid_until_iso, bundle_key,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 'pending', NULL, '', ?, ?, ?, ?)
                """,
                (occasion_key, person_id, kind, chat_id, text, vu_iso, bundle_key, ts, ts),
            )

    def cancel_unsent(self, occasion_key: str, *, prefix: bool = False, person_id: str | None = None) -> None:
        with self._lock, self._write_tx() as conn:
            op, arg = ("LIKE", f"{occasion_key}%") if prefix else ("=", occasion_key)
            if person_id is not None:
                conn.execute(
                    f"DELETE FROM notice_deliveries WHERE occasion_key {op} ? AND person_id = ? AND status IN ('pending', 'failed')",
                    (arg, person_id),
                )
            else:
                conn.execute(
                    f"DELETE FROM notice_deliveries WHERE occasion_key {op} ? AND status IN ('pending', 'failed')",
                    (arg,),
                )

    def list_ready_deliveries(self, now: datetime, *, filter_keys: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """Drop expired pending/failed rows and return remaining retryable rows."""
        with self._lock, self._write_tx() as conn:
            if filter_keys:
                marks = ",".join("?" for _ in filter_keys)
                rows = conn.execute(
                    f"""
                    SELECT occasion_key, person_id, kind, chat_id, text, status, valid_until_iso, bundle_key, created_at
                    FROM notice_deliveries
                    WHERE status IN ('pending', 'failed') AND occasion_key IN ({marks})
                    ORDER BY created_at ASC, occasion_key ASC
                    """,
                    tuple(filter_keys),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT occasion_key, person_id, kind, chat_id, text, status, valid_until_iso, bundle_key, created_at
                    FROM notice_deliveries
                    WHERE status IN ('pending', 'failed')
                    ORDER BY created_at ASC, occasion_key ASC
                    """
                ).fetchall()

            ready: list[dict[str, Any]] = []
            for r in rows:
                vu = _parse_ha_dt(r["valid_until_iso"])
                if vu is not None and now >= vu:
                    conn.execute(
                        "DELETE FROM notice_deliveries WHERE occasion_key = ? AND person_id = ? AND status IN ('pending', 'failed')",
                        (r["occasion_key"], r["person_id"]),
                    )
                    continue
                ready.append(dict(r))
            return ready

    def claim_bundle(self, person_id: str, occasion_keys: Sequence[str]) -> list[str]:
        """Atomically claim a bundle of pending/failed occasions for one recipient."""
        if not occasion_keys:
            return []
        ts = time.time()
        claimed: list[str] = []
        with self._lock, self._write_tx() as conn:
            for ok in occasion_keys:
                cur = conn.execute(
                    """
                    UPDATE notice_deliveries
                    SET status = 'claiming', error_detail = '', updated_at = ?
                    WHERE occasion_key = ? AND person_id = ? AND status IN ('pending', 'failed')
                    """,
                    (ts, ok, person_id),
                )
                if cur.rowcount > 0:
                    claimed.append(ok)
        return claimed

    def finish_bundle(
        self,
        person_id: str,
        occasion_keys: Sequence[str],
        *,
        status: str,
        error_detail: str = "",
    ) -> None:
        if status not in ("sent", "failed", "unconfirmed"):
            raise ValueError(f"无效通知发送状态：{status}")
        if not occasion_keys:
            return
        ts = time.time()
        marks = ",".join("?" for _ in occasion_keys)
        with self._lock, self._write_tx() as conn:
            conn.execute(
                f"""
                UPDATE notice_deliveries
                SET status = ?, error_detail = ?, updated_at = ?
                WHERE person_id = ? AND occasion_key IN ({marks})
                """,
                (status, str(error_detail or ""), ts, person_id, *occasion_keys),
            )

    def is_delivered(self, occasion_key: str, person_id: str) -> bool:
        with self._lock:
            row = self._conn_or_raise().execute(
                "SELECT status FROM notice_deliveries WHERE occasion_key = ? AND person_id = ?",
                (occasion_key, person_id),
            ).fetchone()
            return row is not None and str(row["status"]) in ("sent", "unconfirmed", "claiming")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


class NoticeService:
    """Evaluates all deterministic notice rules and delivers from the durable outbox."""

    def __init__(
        self,
        *,
        store: NoticeStore,
        people_store: PeopleStore | None = None,
        person_registry: PersonRegistry | None = None,
        waha_client: Any = None,
        message_store: MessageStore | None = None,
        ha_client: HAClient | None = None,
        calendar_store: CalendarStore | None = None,
        reminder_store: ReminderStore | None = None,
        list_store: ListStore | None = None,
        vault_store: VaultStore | None = None,
        location_store: LocationStore | None = None,
        history_store: ChatHistoryStore | None = None,
        feedback_store: FeedbackStore | None = None,
        memory_store: MemoryStore | None = None,
        now_fn: Callable[[], datetime] | None = None,
        round_seconds: float = DEFAULT_ROUND_SECONDS,
    ) -> None:
        self.store = store
        self.people_store = people_store
        self.person_registry = person_registry
        self.waha_client = waha_client
        self.message_store = message_store
        self.ha_client = ha_client
        self.calendar_store = calendar_store
        self.reminder_store = reminder_store
        self.list_store = list_store
        self.vault_store = vault_store
        self.location_store = location_store
        self.history_store = history_store
        self.feedback_store = feedback_store
        self.memory_store = memory_store
        self._now_fn = now_fn
        self.round_seconds = float(round_seconds)
        self._tick_lock = threading.Lock()
        # Set by the application; None means this home does not have it.
        self.known_devices: Callable[[], list[dict[str, str]]] | None = None
        self.restart_home_assistant: Callable[[], bool] | None = None
        self.supervisor_alive: Callable[[], bool] | None = None
        self._restart: tuple[threading.Thread, list[bool]] | None = None
        self._calendar_cache: dict[str, tuple[datetime, list[notice_texts.Plan] | None]] = {}

    # --- The whole house ---

    def _to(self, kind: str, members: Sequence[PersonRecord]) -> list[PersonRecord]:
        """Who is told: the house group when this notice is on for it, otherwise those who switched it on."""
        if self.store.house_group and self.store.house_enabled(kind):
            return [_HOUSE]
        return self.store.enabled_people_for(kind, members)

    def _house_message(self, chat_id: str, message_id: str) -> list[str] | None:
        """The occasions told by this message in the house group, None if it is none of them."""
        if not message_id or chat_id != self.store.house_group:
            return None
        return self.store.get_occasion(f"house_msg:{_message_key(message_id)}")[3].get("keys")

    def acknowledge(self, chat_id: str, message_id: str) -> bool:
        """Somebody answered a notice: nobody has to be reminded of it again."""
        keys = self._house_message(chat_id, message_id)
        for key in keys or []:
            if key.startswith("appliance_done:"):
                wash = key.rpartition(":")[0]  # without which reminder it was
                self.store.save_occasion(f"taken:{wash}", active=True, since_iso="", episode=0, meta={})
                self.store.cancel_unsent(f"{wash}:", prefix=True)
        return keys is not None

    def asked_about(self, chat_id: str, message_id: str) -> list[dict[str, str]]:
        """The devices, if this message asked whether to switch them off."""
        keys = self._house_message(chat_id, message_id) or []
        return [d for key in keys for d in self.store.get_occasion(f"asked:{key}")[3].get("devices", [])]

    def _now(self) -> datetime:
        return now_plus8(self._now_fn) if self._now_fn is not None else self.store.now()

    def _all_people(self) -> list[PersonRecord]:
        if self.person_registry is not None:
            with self.person_registry._lock:
                self.person_registry._sync_from_store_locked()
                return list(self.person_registry.people.values())
        return self.people_store.list_people() if self.people_store is not None else []

    def _household_members(self) -> list[PersonRecord]:
        return [p for p in self._all_people() if p.role in ("owner", "family")]

    def _find_person(self, person_id: str) -> PersonRecord | None:
        pid = str(person_id or "").strip()
        return next((p for p in self._all_people() if p.person_id == pid), None)

    def _chat_of(self, person: PersonRecord) -> str:
        if person is _HOUSE:
            return self.store.house_group
        if self.message_store is not None:
            if chat := self.message_store.last_dm_of(person.person_id):
                return chat
        phone = next((wa for wa in person.wa_jids if wa.endswith("@c.us")), "")
        if phone and self.waha_client is not None:
            lookup = getattr(self.waha_client, "lookup_phone", None)
            if callable(lookup):
                try:
                    if resolved := lookup(phone):
                        return str(resolved)
                except Exception:
                    pass
            return phone
        return phone or next(iter(person.wa_jids), "")

    def set_person_notice(
        self,
        *,
        actor_person_id: str,
        target_person_id: str,
        kind: str,
        enabled: bool,
    ) -> dict[str, Any]:
        if kind not in _NOTICE_KIND_SET:
            return {"ok": False, "error": f"没有这种通知：{kind}"}
        actor = self._find_person(actor_person_id)
        if actor is None or actor.role != "owner":
            return {"ok": False, "error": "只有主人可以开启或关闭通知。"}
        target = self._find_person(target_person_id)
        if target is None or target.role not in ("owner", "family"):
            return {"ok": False, "error": "只能为家人或主人设置通知，访客和保安不能接收通知。"}
        if kind in ("weekly_report", "nightly_tidy") and target.role != "owner":
            return {"ok": False, "error": "每周汇报和夜间整理建议只能发给主人。"}
        self.store.set_person_notice(target.person_id, kind, enabled)
        return {"ok": True, "person_id": target.person_id, "kind": kind, "enabled": bool(enabled)}

    def owner_overview(self) -> dict[str, Any]:
        """Structured status of every notice type, including missing settings and locations."""
        members = self._household_members()
        missing_loc = (
            [m.canonical_name for m in members if not self.location_store.shared_entity(m.person_id)]
            if self.location_store is not None
            else [m.canonical_name for m in members]
        )
        items: list[dict[str, Any]] = []
        lines: list[str] = []

        for kind in NOTICE_KINDS:
            enabled_people = [m.person_id for m in self.store.enabled_people_for(kind, members)]
            missing: list[str] = []
            missing_zh: list[str] = []

            if kind == "morning" and not self.store.weather_entity_id:
                missing_zh.append("未指定天气实体（早报将不含天气）")
            elif kind == "appliance_done":
                if not self.store.appliances:
                    missing.append("appliances"); missing_zh.append("洗衣机/烘干机实体")
                if self.store.door_shut_minutes is None:
                    missing.append("door_shut_minutes"); missing_zh.append("关门等待分钟数")
            elif kind == "doorbell" and not self.store.doorbell_entities:
                missing.append("doorbell_entities"); missing_zh.append("门铃实体")
            elif kind == "low_battery":
                if not self.store.battery_entities:
                    missing.append("battery_entities"); missing_zh.append("电量实体")
                if self.store.battery_low_pct is None:
                    missing.append("battery_low_pct"); missing_zh.append("低电量门槛")
                if self.store.battery_ok_pct is None:
                    missing.append("battery_ok_pct"); missing_zh.append("恢复电量门槛")
            elif kind == "left_home_devices_on":
                if not self.store.watched_device_entities:
                    missing.append("watched_device_entities"); missing_zh.append("需要检查的设备实体")
                if self.store.away_minutes is None:
                    missing.append("away_minutes"); missing_zh.append("离家等待分钟数")
                if missing_loc:
                    missing.append("all_locations"); missing_zh.append(f"以下成员还没开放位置：{'、'.join(missing_loc)}")
            elif kind == "ha_unreachable":
                if self.ha_client is None:
                    missing.append("ha_client"); missing_zh.append("Home Assistant 连接")
                if self.store.ha_down_minutes is None:
                    missing.append("ha_down_minutes"); missing_zh.append("断线确认分钟数")
            elif kind == "birthday" and (unknown := [m.title for m in members if not m.birthday]):
                missing.append("birthdays"); missing_zh.append(f"以下成员的生日：{'、'.join(unknown)}")
            elif kind == "doc_expiry" and self.vault_store is None:
                missing.append("vault_store"); missing_zh.append("文件库")
            elif kind == "weekly_report" and self.store.weekly_report_at is None:
                missing.append("weekly_report_at"); missing_zh.append("每周汇报的星期与时间")
            elif kind == "nightly_tidy" and self.store.nightly_tidy_at is None:
                missing.append("nightly_tidy_at"); missing_zh.append("夜间整理的时间")
            elif kind == "empty_room":
                if not self.store.empty_rooms:
                    missing.append("empty_rooms"); missing_zh.append("房间和它的人体传感器")
                if self.known_devices is None:
                    missing.append("known_devices"); missing_zh.append("设备清单")
            elif kind == "drum_clean" and not self.store.drum_clean:
                missing.append("drum_clean"); missing_zh.append("洗衣机的清洁计数实体")
            elif kind == "lint_filter" and self.store.lint_filter_at is None and self.store.lint_filter_runs is None:
                missing.append("lint_filter_at"); missing_zh.append("滤网提醒的星期与时间")
            elif kind == "event_soon":
                if self.calendar_store is None:
                    missing.append("calendar_store"); missing_zh.append("日历")
                if self.ha_client is None:
                    missing.append("ha_client"); missing_zh.append("Home Assistant 连接")
            elif kind == "shopping_month" and self.list_store is None:
                missing.append("list_store"); missing_zh.append("购物清单")
            elif kind == "shopping_leave":
                if self.list_store is None:
                    missing.append("list_store"); missing_zh.append("购物清单")
                no_phone = [
                    m.canonical_name for m in members
                    if m.person_id in enabled_people and (self.location_store is None or not self.location_store.entity(m.person_id))
                ]
                if no_phone:
                    missing.append("locations"); missing_zh.append(f"以下成员的手机位置还没接上：{'、'.join(no_phone)}")

            if kind in _HA_DEPENDENT_KINDS and kind != "ha_unreachable" and self.ha_client is None:
                if "ha_client" not in missing:
                    missing.append("ha_client"); missing_zh.append("Home Assistant 连接")

            ready = not missing
            label = NOTICE_LABELS_ZH[kind]
            items.append(
                {
                    "kind": kind,
                    "label": label,
                    "ready": ready,
                    "active": ready and bool(enabled_people),
                    "enabled_people": enabled_people,
                    "missing_settings": missing,
                    "missing_labels": missing_zh,
                }
            )
            if missing:
                lines.append(f"- {label}：暂不启用（缺少设置：{'、'.join(missing_zh)}）")
            elif not enabled_people:
                lines.append(f"- {label}：未开启（还没有成员开启）")
            else:
                note = f"（{'、'.join(missing_zh)}）" if missing_zh else ""
                lines.append(f"- {label}：已开启（接收人：{', '.join(enabled_people)}）{note}")

        return {"ok": True, "items": items, "summary": "\n".join(lines)}

    # --- Evaluation entry points ---

    def tick(self) -> int:
        with self._tick_lock:
            now = self._now()
            members = self._household_members()
            if not members:
                return 0
            ha_ok, states_by_id = self._eval_ha_and_states(now, members)
            self._eval_appliances(now, members, ha_ok, states_by_id)
            for entry in self.store.doorbell_entities:
                eid = entry["entity_id"]
                if ha_ok and eid in states_by_id:
                    self._notice_doorbell(now, members, entry, states_by_id[eid])
            self._eval_low_battery(now, members, ha_ok, states_by_id)
            self._eval_left_home(now, members, ha_ok, states_by_id)
            self._eval_daily_and_morning(now, members, ha_ok)
            self._eval_weekly_report(now, members)
            self._eval_nightly_tidy(now, members)
            self._eval_empty_rooms(now, members, ha_ok, states_by_id)
            self._eval_drum(now, members, ha_ok, states_by_id)
            self._eval_lint_filter(now, members)
            self._eval_lint_runs(now, members, states_by_id)
            self._eval_tomorrow(now, members)
            self._eval_event_soon(now, members)
            self._eval_shopping_leave(now, members, ha_ok, states_by_id)
            self._eval_shopping_month(now, members)
            self._eval_birthdays(now, members)
            self._eval_room_back(now, members)
            return self._flush_outbox(now)

    def _eval_room_back(self, now: datetime, members: Sequence[PersonRecord]) -> None:
        """A room lent for a while: its owner hears once that the time is over. The row goes once that word is written down."""
        if self.people_store is None:
            return
        by_id = {p.person_id: p for p in members}
        for person_id, owner_id, until in self.people_store.ended_loans(now):
            owner, person = by_id.get(owner_id), by_id.get(person_id)
            if owner is not None and person is not None:
                if not self._chat_of(owner):
                    continue
                self._enqueue_for([owner], occasion_key=f"room_back:{person_id}:{until}", kind="room_back", text=notice_texts.room_back(person.title))
            self.people_store.take_back_room(person_id, owner_id)

    def on_state_changed(self, entity_id: str, new_state: dict[str, Any] | None) -> int:
        """Immediate doorbell evaluation and send without waiting on the full tick lock."""
        eid = str(entity_id or "").strip().lower()
        if not eid or not isinstance(new_state, dict):
            return 0
        entry = next((e for e in self.store.doorbell_entities if e["entity_id"] == eid), None)
        if entry is None:
            return 0
        now = self._now()
        members = self._household_members()
        if not members:
            return 0
        keys = self._notice_doorbell(now, members, entry, new_state)
        return self._flush_outbox(now, filter_keys=keys) if keys else 0

    def _enqueue_for(
        self,
        recipients: Sequence[PersonRecord],
        *,
        occasion_key: str,
        kind: str,
        text: str,
        valid_until: datetime | None = None,
        bundle_key: str = "",
    ) -> None:
        for p in recipients:
            self.store.enqueue_delivery(
                occasion_key,
                kind=kind,
                person_id=p.person_id,
                chat_id=self._chat_of(p),
                text=text,
                valid_until=valid_until,
                bundle_key=bundle_key,
            )

    # --- Common outbox flush ---

    def _render_bundle(self, rows: Sequence[dict[str, Any]]) -> str:
        texts = [str(r["text"]) for r in rows if str(r["text"]).strip()]
        if all(r["kind"] == "nightly_tidy" for r in rows):
            return notice_texts.nightly(texts)
        order = ("morning", "morning_followup", "doc_expiry")
        ranked = sorted(rows, key=lambda r: order.index(r["kind"]) if r["kind"] in order else len(order))
        parts = [str(r["text"]) for r in ranked if str(r["text"]).strip()]
        if ranked[0]["kind"] == "morning":
            # Kept apart by an empty line, so that papers come before the last word of the report.
            head, _, last = parts[0].rpartition("\n\n")
            parts = [head, *parts[1:], last]
        return "\n\n".join(parts)

    def _flush_outbox(self, now: datetime, *, filter_keys: Sequence[str] | None = None) -> int:
        ready = self.store.list_ready_deliveries(now, filter_keys=filter_keys)
        if not ready:
            return 0

        # Group by (person_id, bundle_key or individual occasion_key), skipping notices switched off.
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        order = {"morning": 0, "morning_followup": 1, "doc_expiry": 2}
        for row in sorted(ready, key=lambda r: (order.get(str(r["kind"]), 9), float(r["created_at"]), str(r["occasion_key"]))):
            pid = str(row["person_id"])
            pref_kind = "morning" if row["kind"] == "morning_followup" else str(row["kind"])
            wanted = pref_kind == "room_back" or (  # the end of the owner's own loan is not a kind to switch on
                self.store.house_enabled(pref_kind) if pid == _HOUSE.person_id else self.store.is_enabled(pid, pref_kind)
            )
            if not wanted:
                self.store.cancel_unsent(str(row["occasion_key"]), person_id=pid)
                continue
            bkey = str(row["bundle_key"] or "") or f"single:{row['occasion_key']}"
            groups.setdefault((pid, bkey), []).append(row)

        sent_count = 0
        for (pid, _), rows in groups.items():
            chat_id = str(rows[0]["chat_id"])
            text = self._render_bundle(rows).strip()
            keys = [str(r["occasion_key"]) for r in rows]
            if not chat_id or not text:
                continue
            claimed = self.store.claim_bundle(pid, keys)
            if not claimed:
                continue

            if self.waha_client is None:
                self.store.finish_bundle(pid, claimed, status="failed", error_detail="missing waha_client")
                continue

            message_id = ""
            if self.message_store is not None:
                try:
                    status, message_id = deliver(self.waha_client, self.message_store, chat_id, text)
                    self.store.finish_bundle(pid, claimed, status=status)
                except Exception as exc:
                    logger.exception("Failed delivering notice %s to %s", claimed[0], chat_id)
                    self.store.finish_bundle(pid, claimed, status="failed", error_detail=str(exc))
                    continue
            else:
                try:
                    message_id = _extract_wa_msg_id(self.waha_client.send_text(chat_id, text))
                    status = "sent"
                    self.store.finish_bundle(pid, claimed, status="sent")
                except Exception as exc:
                    status = "unconfirmed" if _is_timeout_exc(exc) else "failed"
                    logger.warning("Notice %s %s for %s: %s", claimed[0], status, chat_id, exc)
                    self.store.finish_bundle(pid, claimed, status=status, error_detail=str(exc))
                    continue

            if status == "sent":
                sent_count += 1
                if pid == _HOUSE.person_id and message_id:
                    self.store.save_occasion(
                        f"house_msg:{_message_key(message_id)}", active=False, since_iso="", episode=0, meta={"keys": claimed}
                    )
        return sent_count

    # --- HA reachability + shared state fetch ---

    def _needs_ha(self, members: Sequence[PersonRecord]) -> bool:
        if self.ha_client is None:
            return False
        if any(self._to(k, members) for k in _HA_DEPENDENT_KINDS):
            return True
        return bool(
            self.store.enabled_people_for("morning", members)
            and (self.store.weather_entity_id or self.calendar_store is not None)
        )

    def _eval_ha_and_states(self, now: datetime, members: Sequence[PersonRecord]) -> tuple[bool, dict[str, dict[str, Any]]]:
        if self.ha_client is None or not self._needs_ha(members):
            return False, {}

        enabled_ha = self._to("ha_unreachable", members)
        down_mins = self.store.ha_down_minutes

        try:
            raw_states = self.ha_client.get_states()
            ha_down = False
        except HAError as exc:
            logger.warning("Home Assistant unreachable during notice tick: %s", exc)
            raw_states = []
            ha_down = True

        if enabled_ha == [_HOUSE] and down_mins is not None:
            self._eval_house_ha(now, ha_down, down_mins)
        elif enabled_ha and down_mins is not None:
            was_active, active, episode, _ = self.store.track_occasion(
                "ha_unreachable", is_true=ha_down, is_clear=not ha_down, now=now, hold_minutes=down_mins
            )
            if active:
                self.store.cancel_unsent("ha_back:", prefix=True)
                self._enqueue_for(
                    enabled_ha,
                    occasion_key=f"ha_down:{episode}",
                    kind="ha_unreachable",
                    text=notice_texts.home_assistant_down("暂时连不上 Home Assistant"),
                )
            elif was_active and not active and episode > 0:
                self.store.cancel_unsent(f"ha_down:{episode}")
                self._enqueue_for(
                    enabled_ha,
                    occasion_key=f"ha_back:{episode}",
                    kind="ha_unreachable",
                    text=notice_texts.home_assistant_back(),
                )

        if ha_down:
            return False, {}
        return True, {
            str(s.get("entity_id") or "").strip().lower(): s
            for s in raw_states
            if isinstance(s, dict) and s.get("entity_id")
        }

    def _eval_house_ha(self, now: datetime, ha_down: bool, down_mins: float) -> None:
        """Gone for `down_mins`: restart it once. Tell when that could not be done, or `down_mins` later it is still gone."""
        was_active, active, episode, _ = self.store.track_occasion(
            "ha_unreachable", is_true=ha_down, is_clear=not ha_down, now=now, hold_minutes=down_mins
        )
        key = f"ha_down:{episode}"
        if not active:
            if was_active:
                self.store.cancel_unsent(key)
                if self.store.is_delivered(key, _HOUSE.person_id):
                    self._enqueue_for(
                        [_HOUSE], occasion_key=f"ha_back:{episode}", kind="ha_unreachable", text=notice_texts.home_assistant_back()
                    )
            return

        self.store.cancel_unsent("ha_back:", prefix=True)
        meta = self.store.get_occasion(f"ha_restart:{episode}")[3]
        if not meta:
            # Its own supervisor still answers during an update or a start of its own: hands off.
            alive = self.supervisor_alive is not None and self.supervisor_alive()
            how = "alive" if alive else "tried" if self.restart_home_assistant is not None else "none"
            meta = {"how": how, "at": now.isoformat()}
            # Kept before the command runs: a butler started again must not restart it a second time.
            self.store.save_occasion(f"ha_restart:{episode}", active=True, since_iso="", episode=episode, meta=meta)
            if how == "tried":
                self._start_restart()
        if meta["how"] == "tried" and self._restart is not None and self._restart[1] == [False]:
            meta = {**meta, "how": "failed"}
            self.store.save_occasion(f"ha_restart:{episode}", active=True, since_iso="", episode=episode, meta=meta)

        acted = _parse_ha_dt(meta["at"]) or now
        if meta["how"] != "failed" and (now - acted).total_seconds() < down_mins * 60:
            return
        why = {
            "tried": "我试过自动重启，还是没有恢复",
            "failed": "我想自动重启，但是没有做成",
            "alive": "可能正在更新，所以我没有去重启它",
            "none": "暂时连不上 Home Assistant",
        }[meta["how"]]
        self._enqueue_for(
            [_HOUSE], occasion_key=key, kind="ha_unreachable", text=notice_texts.home_assistant_down(why)
        )

    def _start_restart(self) -> None:
        restart, result = self.restart_home_assistant, []

        def run() -> None:
            try:
                result.append(bool(restart()))
            except Exception:
                logger.exception("Restarting Home Assistant failed")
                result.append(False)

        thread = threading.Thread(target=run, name="butler-ha-restart", daemon=True)
        self._restart = (thread, result)
        thread.start()
        thread.join(_RESTART_WAIT_S)

    # --- Appliance finished & door still shut ---

    def _eval_appliances(
        self,
        now: datetime,
        members: Sequence[PersonRecord],
        ha_ok: bool,
        states_by_id: dict[str, dict[str, Any]],
    ) -> None:
        recipients = self._to("appliance_done", members)
        shut_mins = self.store.door_shut_minutes
        if not ha_ok or not recipients:
            return

        for app in self.store.appliances:
            if "done_entity" in app:
                self._eval_wash(now, recipients, app, states_by_id)
                continue
            if shut_mins is None:
                continue
            app_id, name = str(app["id"]), str(app["name"])
            run_obj, door_obj = states_by_id.get(app["running_entity_id"]), states_by_id.get(app["door_entity_id"])
            if run_obj is None or door_obj is None:
                continue
            run_raw = str(run_obj.get("state") or "").strip().lower()
            door_raw = str(door_obj.get("state") or "").strip().lower()
            if run_raw in _UNAVAILABLE_STATES or door_raw in _UNAVAILABLE_STATES:
                continue

            if app.get("power_above") is not None:
                pwr = _try_float(run_raw)
                if pwr is None:
                    continue
                is_running = pwr > float(app["power_above"])
            elif run_raw in _RUNNING_STATES:
                is_running = True
            elif run_raw in _STOPPED_STATES:
                is_running = False
            else:
                continue

            if door_raw in _DOOR_OPEN_STATES:
                door_open = True
            elif door_raw in _DOOR_CLOSED_STATES:
                door_open = False
            else:
                continue

            skey = f"appliance:{app_id}"
            _, _, prev_ep, meta = self.store.get_occasion(skey)
            was_running = bool(meta.get("was_running", False))
            if is_running or door_open:
                self.store.cancel_unsent(f"appliance_done:{app_id}:{prev_ep}")
                self.store.track_occasion(
                    skey, is_true=False, is_clear=True, now=now, meta_update={"was_running": is_running}
                )
                continue

            _, active, episode, _ = self.store.track_occasion(
                skey,
                is_true=was_running,
                is_clear=not was_running,
                now=now,
                hold_minutes=shut_mins,
                since_override=_parse_ha_dt(run_obj.get("last_changed")),
            )
            if active:
                self._enqueue_for(
                    recipients,
                    occasion_key=f"appliance_done:{app_id}:{episode}",
                    kind="appliance_done",
                    text=notice_texts.appliance_done(name, 1, 1, 0),
                )

    def _eval_wash(
        self,
        now: datetime,
        recipients: Sequence[PersonRecord],
        app: dict[str, Any],
        states_by_id: dict[str, dict[str, Any]],
    ) -> None:
        """The end is remembered, because the machine switches itself off minutes later and then says nothing."""
        app_id, again = str(app["id"]), list(app["again_minutes"])
        meta = self.store.get_occasion(f"wash:{app_id}")[3]
        before = dict(meta)
        phase = states_by_id.get(app["done_entity"]) or {}
        raw = str(phase.get("state") or "").strip().lower()
        ended = _parse_ha_dt(phase.get("last_changed")) if raw == app["done_state"].lower() else None
        if ended is None:
            if meta and raw not in _UNAVAILABLE_STATES:
                meta["moved_on"] = True  # without this, losing the line right after the end would be a second end
        elif ended.isoformat() != meta.get("end") and (not meta or meta.get("moved_on")):
            # An end older than the last reminder, found only now, is not news.
            if (now - ended).total_seconds() <= max(again, default=0) * 60 + 2 * self.round_seconds:
                meta = {"end": ended.isoformat(), "told": 0, "taken": False}

        if meta and not meta["taken"] and meta["told"] <= len(again):
            end = _parse_ha_dt(meta["end"])
            wash = f"appliance_done:{app_id}:{meta['end']}"
            meta["taken"] = self.store.get_occasion(f"taken:{wash}")[0] or self._taken_out(app, end, now)
            due = 1 + sum((now - end).total_seconds() >= m * 60 for m in again)
            if meta["taken"]:
                self.store.cancel_unsent(f"{wash}:", prefix=True)
            elif due > meta["told"]:
                name = app["name"]
                minutes = round((now - end).total_seconds() / 60)
                text = notice_texts.appliance_done(name, due, 1 + len(again), minutes, self.store.reactions_heard)
                self.store.cancel_unsent(f"{wash}:", prefix=True)  # an earlier one still unsent says nothing more
                self._enqueue_for(recipients, occasion_key=f"{wash}:{due}", kind="appliance_done", text=text)
                meta["told"] = due
        if meta != before:
            self.store.save_occasion(f"wash:{app_id}", active=False, since_iso="", episode=0, meta=meta)

    def _taken_out(self, app: dict[str, Any], end: datetime, now: datetime) -> bool:
        """Whether the home saw somebody empty the machine, by the rules of Home Assistant's state trigger: a change to the
        state, or with `minutes` (its `for`) that state for so long. https://www.home-assistant.io/docs/automation/trigger/

        From the history and not from the present state: a door may be open for less than a round, and the machine is off
        line five minutes after the end.
        """
        # What the machine reports together with the end is no sign of a person: the dryer's door always says open then,
        # 10 ms apart at most. Its next report comes 30 s later.
        start = end + timedelta(seconds=1)
        if not app["taken_when"] or now <= start or self.ha_client is None:
            return False
        try:
            past = self.ha_client.get_history(sorted({s["entity_id"] for s in app["taken_when"]}), start, now)
        except HAError as exc:
            logger.warning("The history of %s could not be read: %s", app["id"], exc)
            return False
        for signal in app["taken_when"]:
            rows = past.get(signal["entity_id"], [])
            times = [max(_parse_ha_dt(r.get("last_changed")) or start, start) for r in rows] + [now]
            known = ""  # losing the line and coming back is no change
            for number, row in enumerate(rows):
                state = str(row.get("state") or "").strip().lower()
                if state in _UNAVAILABLE_STATES:
                    continue
                if state == signal["state"].lower():
                    if "minutes" in signal:
                        if times[number + 1] - times[number] >= timedelta(minutes=signal["minutes"]):
                            return True
                    elif known and known != state:
                        return True
                known = state
        return False

    # --- Doorbell (durable outbox with 2 * round_seconds lifetime) ---

    def _notice_doorbell(
        self,
        now: datetime,
        members: Sequence[PersonRecord],
        entry: dict[str, str],
        state_obj: dict[str, Any],
    ) -> list[str]:
        recipients = self.store.enabled_people_for("doorbell", members)
        if not recipients:
            return []
        eid, name = entry["entity_id"], entry["name"]
        raw_state = str(state_obj.get("state") or "").strip()
        low = raw_state.lower()
        if low in _UNAVAILABLE_STATES:
            return []

        skey = f"doorbell:{eid}"
        max_age = 2.0 * self.round_seconds

        if eid.startswith("event."):
            event_dt = _parse_ha_dt(raw_state)
            if event_dt is None:
                return []
            changed, _ = self.store.record_doorbell_event(skey, field="last_event_ts", ts_raw=raw_state)
            if not changed or (now - event_dt).total_seconds() > max_age:
                return []
            occasion_key = f"doorbell:{eid}:{raw_state}"
            valid_until = event_dt + timedelta(seconds=max_age)
        else:
            lc_raw = str(state_obj.get("last_changed") or "").strip()
            lc_dt = _parse_ha_dt(lc_raw)
            is_pressed = low in _DOORBELL_PRESSED_STATES
            changed, episode = self.store.record_doorbell_event(
                skey, field="last_changed", ts_raw=lc_raw, is_pressed=is_pressed
            )
            if not changed:
                return []
            if lc_dt is not None and (now - lc_dt).total_seconds() > max_age:
                return []
            occasion_key = f"doorbell:{eid}:{lc_raw or episode}"
            valid_until = (lc_dt or now) + timedelta(seconds=max_age)

        self._enqueue_for(
            recipients,
            occasion_key=occasion_key,
            kind="doorbell",
            text=notice_texts.doorbell(name, now),
            valid_until=valid_until,
        )
        return [occasion_key]

    # --- Low battery & everybody left ---

    def _eval_low_battery(
        self,
        now: datetime,
        members: Sequence[PersonRecord],
        ha_ok: bool,
        states_by_id: dict[str, dict[str, Any]],
    ) -> None:
        recipients = self._to("low_battery", members)
        low_pct, ok_pct = self.store.battery_low_pct, self.store.battery_ok_pct
        if not ha_ok or not recipients or low_pct is None or ok_pct is None:
            return

        entries = self.store.battery_entities
        everything = entries == "all"
        if everything:
            trackers = [
                str((s.get("attributes") or {}).get("friendly_name") or eid.partition(".")[2]).lower().replace("_", " ")
                for eid, s in states_by_id.items()
                if eid.startswith("device_tracker.")
            ]
            entries = [
                {"entity_id": eid, "name": str(s["attributes"].get("friendly_name") or eid)}
                for eid, s in states_by_id.items()
                if eid.startswith("sensor.")
                and (s.get("attributes") or {}).get("device_class") == "battery"
                and not _is_phone_battery(s, trackers)
            ]

        for entry in entries:
            eid, name = entry["entity_id"], entry["name"]
            obj = states_by_id.get(eid)
            if obj is None:
                continue
            raw_state = str(obj.get("state") or "").strip().lower()
            pct = None if raw_state in _UNAVAILABLE_STATES else _try_float(raw_state)
            if pct is None:
                continue
            was_active, active, episode, _ = self.store.track_occasion(
                f"battery:{eid}", is_true=(pct <= low_pct), is_clear=(pct >= ok_pct), now=now
            )
            if active:
                pct_str = str(int(pct)) if pct.is_integer() else f"{pct:g}"
                self._enqueue_for(
                    recipients,
                    occasion_key=f"low_battery:{eid}:{episode}",
                    kind="low_battery",
                    text=notice_texts.low_battery(name, pct_str),
                )
            elif was_active and not active:
                self.store.cancel_unsent(f"low_battery:{eid}:{episode}")

    def _eval_left_home(
        self,
        now: datetime,
        members: Sequence[PersonRecord],
        ha_ok: bool,
        states_by_id: dict[str, dict[str, Any]],
    ) -> None:
        recipients = self._to("left_home_devices_on", members)
        if recipients == [_HOUSE]:
            if ha_ok:
                self._eval_far_from_home(members, states_by_id)
            return
        watched, away_mins = self.store.watched_device_entities, self.store.away_minutes
        if not ha_ok or self.location_store is None or not recipients or not watched or away_mins is None:
            return

        person_eids = [self.location_store.shared_entity(m.person_id).strip().lower() for m in members]
        if not person_eids or any(not eid for eid in person_eids):
            return

        someone_home = any(str((states_by_id.get(e) or {}).get("state") or "").strip().lower() == "home" for e in person_eids)
        all_away = not someone_home and all(
            e in states_by_id and str(states_by_id[e].get("state") or "").strip().lower() not in _UNAVAILABLE_STATES
            for e in person_eids
        )
        was_active, active, episode, _ = self.store.track_occasion(
            "left_home", is_true=all_away, is_clear=someone_home, now=now, hold_minutes=away_mins
        )
        if not active:
            if was_active:
                self.store.cancel_unsent(f"left_home:{episode}")
            return

        on_names = [
            entry["name"]
            for entry in watched
            if entry["entity_id"] in states_by_id
            and str(states_by_id[entry["entity_id"]].get("state") or "").strip().lower() not in _DEVICE_OFF_STATES
        ]
        if not on_names:
            self.store.cancel_unsent(f"left_home:{episode}")
            return
        self._enqueue_for(
            recipients,
            occasion_key=f"left_home:{episode}",
            kind="left_home_devices_on",
            text=f"大家都出门了，这些设备还开着：{'、'.join(on_names)}。",
        )

    def _eval_far_from_home(self, members: Sequence[PersonRecord], states_by_id: dict[str, dict[str, Any]]) -> None:
        """Everybody more than `away_km` from home with something on: ask once, until somebody has been home again."""
        km, home = self.store.away_km, _position(states_by_id.get("zone.home"))
        if km is None or home is None or self.location_store is None or self.known_devices is None:
            return
        people = [states_by_id.get(self.location_store.entity(m.person_id).strip().lower()) for m in members]
        someone_home = any(str((p or {}).get("state") or "").lower() == "home" for p in people)
        # Without a known place somebody may be at home, so that is not far away.
        all_far = not someone_home and all(
            str((p or {}).get("state") or "").lower() not in _UNAVAILABLE_STATES
            and (at := _position(p)) is not None
            and _km_between(home, at) > km
            for p in people
        )
        was_active, active, episode, _ = self.store.track_occasion(
            "far_from_home", is_true=all_far, is_clear=someone_home, now=self._now()
        )
        key = f"far_from_home:{episode}"
        if not active or self.store.is_delivered(key, _HOUSE.person_id):
            if was_active and not active:
                self.store.cancel_unsent(key)
            return
        on = [
            {"entity_id": d["entity_id"], "name": d["name"], "kind": d.get("kind", "")}
            for d in self.known_devices()
            if str((states_by_id.get(d["entity_id"]) or {}).get("state") or "").lower() not in _DEVICE_OFF_STATES
        ]
        if not on:
            self.store.cancel_unsent(key)
            return
        asked = [{"entity_id": d["entity_id"], "name": d["name"]} for d in on]
        self.store.save_occasion(f"asked:{key}", active=False, since_iso="", episode=0, meta={"devices": asked})
        self._enqueue_for(
            [_HOUSE],
            occasion_key=key,
            kind="left_home_devices_on",
            text=notice_texts.left_on(on, km),
        )

    # --- Things of the day (3-state HA reads + follow-up before noon + valid until 22:00) ---

    def _eval_daily_and_morning(self, now: datetime, members: Sequence[PersonRecord], ha_ok: bool) -> None:
        if now.hour < 7 or now.hour >= 22:
            return

        today = now.date()
        today_iso = today.isoformat()
        noon_dt = datetime.combine(today, dt_time(12, 0), tzinfo=TZ_PLUS8)
        end_of_day = datetime.combine(today, dt_time(22, 0), tzinfo=TZ_PLUS8)

        morning_people = self.store.enabled_people_for("morning", members) if now.hour < 12 else []
        doc_people = self.store.enabled_people_for("doc_expiry", members)

        need_morning: set[str] = set()
        followup_missing: dict[str, list[str]] = {}
        for p in morning_people:
            pid = p.person_id
            if not self.store.is_delivered(f"morning:{today_iso}", pid):
                need_morning.add(pid)
            elif ha_ok and not self.store.is_delivered(f"morning_followup:{today_iso}", pid):
                _, _, _, meta = self.store.get_occasion(f"morning_missing:{pid}:{today_iso}")
                missing = list(meta.get("missing") or [])
                if missing:
                    followup_missing[pid] = missing

        docs = self.vault_store.list_documents(include_deleted=False) if (doc_people and self.vault_store is not None) else []

        day_start = datetime.combine(today, dt_time(0, 0), tzinfo=TZ_PLUS8)
        day_end = day_start + timedelta(days=1)

        want_weather = bool(need_morning) or any("weather" in m for m in followup_missing.values())
        want_fam_cal = bool(need_morning) or any("family_cal" in m for m in followup_missing.values())
        weather_status, weather = self._read_weather(now, ha_ok) if (want_weather and self.store.weather_entity_id) else ("ok", None)
        fam_eid = self.calendar_store.get_family_calendar() if self.calendar_store is not None else ""
        fam_status, family_events = (
            self._day_events(fam_eid or "", day_start, day_end, family=True, ha_ok=ha_ok)
            if (want_fam_cal and fam_eid)
            else ("ok", [])
        )
        open_todos = (
            [str(r["text"]).strip() for r in self.list_store.list_items("todo")[0] if str(r.get("text") or "").strip()]
            if (need_morning and self.list_store is not None)
            else []
        )

        doc_set = {p.person_id for p in doc_people}

        for person in members:
            pid = person.person_id
            chat_id = self._chat_of(person)
            bundle = f"daily:{today_iso}"

            if pid in doc_set:
                for key, msg in self._person_expiring_docs(pid, today, docs):
                    self.store.enqueue_delivery(
                        key, kind="doc_expiry", person_id=pid, chat_id=chat_id, text=msg, valid_until=end_of_day, bundle_key=bundle
                    )

            name = person.address or person.canonical_name
            per_eid = self.calendar_store.get_person_calendar(pid) if self.calendar_store is not None else ""

            if pid in need_morning:
                per_status, per_events = (
                    self._day_events(per_eid or "", day_start, day_end, family=False, ha_ok=ha_ok)
                    if per_eid
                    else ("ok", [])
                )
                plans = [*per_events, *family_events, *self._person_today_reminders(pid, today)]

                missing_keys: list[str] = []
                unread_zh: list[str] = []
                if self.store.weather_entity_id and self.ha_client is not None and weather_status == "unread":
                    missing_keys.append("weather"); unread_zh.append("天气")
                if fam_eid and fam_status == "unread":
                    missing_keys.append("family_cal")
                if per_eid and per_status == "unread":
                    missing_keys.append("person_cal")
                if "family_cal" in missing_keys or "person_cal" in missing_keys:
                    unread_zh.append("日程")

                report = notice_texts.morning(name, today, notice_texts.day_sections(weather, plans, open_todos), unread_zh)

                self.store.save_occasion(
                    f"morning_missing:{pid}:{today_iso}",
                    active=bool(missing_keys),
                    since_iso="",
                    episode=0,
                    meta={"missing": missing_keys},
                )
                self.store.enqueue_delivery(
                    f"morning:{today_iso}",
                    kind="morning",
                    person_id=pid,
                    chat_id=chat_id,
                    text=f"{report}\n\n{notice_texts.closing(today, len(plans))}",
                    valid_until=noon_dt,
                    bundle_key=bundle,
                )

            elif pid in followup_missing:
                missing = followup_missing[pid]
                per_status, per_events = (
                    self._day_events(per_eid or "", day_start, day_end, family=False, ha_ok=ha_ok)
                    if ("person_cal" in missing and per_eid)
                    else ("ok", [])
                )
                still_unread = (
                    ("weather" in missing and weather_status == "unread")
                    or ("family_cal" in missing and fam_status == "unread")
                    or ("person_cal" in missing and per_status == "unread")
                )
                if still_unread:
                    continue

                self.store.save_occasion(
                    f"morning_missing:{pid}:{today_iso}", active=False, since_iso="", episode=0, meta={"missing": []}
                )
                late = [*(per_events if "person_cal" in missing else []), *(family_events if "family_cal" in missing else [])]
                sections = notice_texts.day_sections(weather if "weather" in missing else None, late)
                if sections:
                    self.store.enqueue_delivery(
                        f"morning_followup:{today_iso}",
                        kind="morning_followup",
                        person_id=pid,
                        chat_id=chat_id,
                        text=notice_texts.morning_followup(name, sections),
                        valid_until=noon_dt,
                        bundle_key=f"followup:{today_iso}",
                    )

    def _eval_weekly_report(self, now: datetime, members: Sequence[PersonRecord]) -> None:
        owners = [p for p in self.store.enabled_people_for("weekly_report", members) if p.role == "owner"]
        spec = self.store.weekly_report_at
        if not owners or spec is None:
            return
        w_day, w_hour, w_min = spec
        cand = datetime.combine(
            now.date() - timedelta(days=(now.weekday() - w_day) % 7),
            dt_time(w_hour, w_min),
            tzinfo=TZ_PLUS8,
        )
        if cand > now:
            cand -= timedelta(days=7)

        occasion_key = f"weekly_report:{cand.date().isoformat()}"
        pending_owners: list[PersonRecord] = []
        for owner in owners:
            since_dt = _parse_ha_dt(self.store.get_setting(f"weekly_enabled_since:{owner.person_id}", ""))
            if (since_dt is None or cand >= since_dt) and not self.store.is_delivered(occasion_key, owner.person_id):
                pending_owners.append(owner)
        if not pending_owners:
            return

        summary = build_weekly_report(
            history_store=self.history_store,
            feedback_store=self.feedback_store,
            message_store=self.message_store,
            owners=owners,
            since=cand - timedelta(days=7),
            until=cand,
        )
        self._enqueue_for(
            pending_owners,
            occasion_key=occasion_key,
            kind="weekly_report",
            text=summary,
            valid_until=cand + timedelta(days=7),
        )

    def _eval_nightly_tidy(self, now: datetime, members: Sequence[PersonRecord]) -> None:
        owners = [p for p in self.store.enabled_people_for("nightly_tidy", members) if p.role == "owner"]
        spec = self.store.nightly_tidy_at
        if not owners or spec is None or (now.hour, now.minute) < spec:
            return
        items = find_tidy_suggestions(
            memory_store=self.memory_store,
            vault_store=self.vault_store,
            owners=owners,
            now=now,
        )
        if not items:
            return
        end_of_night = datetime.combine(now.date(), dt_time(23, 59, 59), tzinfo=TZ_PLUS8)
        bundle = f"nightly_tidy:{now.date().isoformat()}"
        for owner in owners:
            chat_id = self._chat_of(owner)
            for item in items:
                if not self.store.is_delivered(item["occasion_key"], owner.person_id):
                    self.store.enqueue_delivery(
                        item["occasion_key"],
                        kind="nightly_tidy",
                        person_id=owner.person_id,
                        chat_id=chat_id,
                        text=item["line"],
                        valid_until=end_of_night,
                        bundle_key=bundle,
                    )

    # --- An empty room, the washing machine's drum, the dryer's filter ---

    def _eval_empty_rooms(
        self, now: datetime, members: Sequence[PersonRecord], ha_ok: bool, states_by_id: dict[str, dict[str, Any]]
    ) -> None:
        people = self.store.enabled_people_for("empty_room", members)
        rooms = self.store.empty_rooms
        if not ha_ok or not people or not rooms or self.known_devices is None:
            return
        devices = self.known_devices()
        first, last = _EMPTY_ROOM_HOURS
        clock = now.time().replace(second=0, microsecond=0)
        for entry in rooms:
            room, prefix = entry["room"], f"empty_room:{entry['room']}:"
            seat = states_by_id.get(entry["sensor"]) or {}
            # "for:" of Home Assistant's state trigger; anything but "off", no answer too, starts it again.
            since = _parse_ha_dt(seat.get("last_changed")) if str(seat.get("state") or "").lower() == "off" else None
            on = [
                d for d in devices
                if d.get("room") == room
                and str((states_by_id.get(d["entity_id"]) or {}).get("state") or "").lower() not in _DEVICE_OFF_STATES
            ]
            if since is None or not on or not first <= clock <= last or now - since < timedelta(minutes=entry["minutes"]):
                self.store.cancel_unsent(prefix, prefix=True)
                continue
            told = _parse_ha_dt(self.store.get_occasion(f"empty_room:{room}")[1])
            if told is not None and now - told < _EMPTY_ROOM_QUIET:
                continue
            until = min(now + _EMPTY_ROOM_QUIET, datetime.combine(now.date(), last, tzinfo=TZ_PLUS8) + timedelta(minutes=1))
            anybody = False
            for person in people:
                mine = [
                    d for d in on
                    if can_access_device(person, HomeDeviceRecord(
                        d["entity_id"], d["entity_id"].partition(".")[0], d["name"], room=room,
                        scope=d.get("scope", "shared"), owner_person_id=d.get("owner_person_id", ""),
                    ))
                ]
                if mine:
                    anybody = True
                    self._enqueue_for(
                        [person],
                        occasion_key=f"{prefix}{now.isoformat(timespec='seconds')}",
                        kind="empty_room",
                        text=notice_texts.empty_room(room, mine, round(entry["minutes"])),
                        valid_until=until,
                    )
            if anybody:
                self.store.save_occasion(
                    f"empty_room:{room}", active=False, since_iso=now.isoformat(timespec="seconds"), episode=0, meta={}
                )

    def _eval_drum(
        self, now: datetime, members: Sequence[PersonRecord], ha_ok: bool, states_by_id: dict[str, dict[str, Any]]
    ) -> None:
        recipients, spec = self._to("drum_clean", members), self.store.drum_clean
        if not ha_ok or not recipients or not spec:
            return
        count = _try_float((states_by_id.get(spec["entity_id"]) or {}).get("state"))
        if count is None:
            return
        was_active, active, episode, _ = self.store.track_occasion(
            "drum_clean", is_true=count >= spec["at"], is_clear=count < spec["at"], now=now
        )
        key = f"drum_clean:{episode}"
        if active:
            self._enqueue_for(recipients, occasion_key=key, kind="drum_clean", text=notice_texts.drum_clean(f"{count:g}"))
        elif was_active:
            self.store.cancel_unsent(key)

    def _eval_lint_filter(self, now: datetime, members: Sequence[PersonRecord]) -> None:
        spec = self.store.lint_filter_at
        if spec is None or now.weekday() != spec[0] or (now.hour, now.minute) < spec[1:]:
            return
        due = datetime.combine(now.date(), dt_time(spec[1], spec[2]), tzinfo=TZ_PLUS8)
        for person in self._to("lint_filter", members):
            since = _parse_ha_dt(self.store.get_setting(f"lint_since:{person.person_id}", ""))
            if since is None or since <= due:
                self._enqueue_for(
                    [person],
                    occasion_key=f"lint_filter:{now.date().isoformat()}",
                    kind="lint_filter",
                    text=notice_texts.lint_filter(),
                    valid_until=datetime.combine(now.date() + timedelta(days=1), dt_time(0, 0), tzinfo=TZ_PLUS8),
                )

    def _eval_lint_runs(self, now: datetime, members: Sequence[PersonRecord], states_by_id: dict[str, dict[str, Any]]) -> None:
        recipients, spec = self._to("lint_filter", members), self.store.lint_filter_runs
        phase = states_by_id.get(spec["entity_id"]) if spec else None
        if not recipients or not phase or str(phase.get("state") or "").lower() in _UNAVAILABLE_STATES:
            return
        meta = self.store.get_occasion("lint_runs")[3]
        done = str(phase["state"]).lower() == spec["state"].lower()
        if done == meta.get("done"):
            return
        runs = meta.get("runs", 0) + (done and "done" in meta)  # one already done at the first look was not seen to end
        if done and runs >= spec["runs"]:
            self._enqueue_for(
                recipients, occasion_key=f"lint_filter:{now.isoformat()}", kind="lint_filter", text=notice_texts.lint_filter(runs)
            )
            runs = 0
        self.store.save_occasion("lint_runs", active=False, since_iso="", episode=0, meta={"done": done, "runs": runs})

    # --- Tomorrow, one hour ahead, leaving home ---

    def _calendars_of(self, person_id: str) -> list[tuple[str, bool]]:
        """(calendar, is the family's) of those this person has."""
        if self.calendar_store is None or self.ha_client is None:
            return []
        both = ((self.calendar_store.get_person_calendar(person_id), False), (self.calendar_store.get_family_calendar(), True))
        return [(eid, family) for eid, family in both if eid]

    def _eval_tomorrow(self, now: datetime, members: Sequence[PersonRecord]) -> None:
        if (now.hour, now.minute) < self.store.tomorrow_at:
            return
        day = now.date() + timedelta(days=1)
        start = datetime.combine(day, dt_time(0, 0), tzinfo=TZ_PLUS8)
        for person in self.store.enabled_people_for("tomorrow", members):
            done = f"tomorrow_done:{person.person_id}:{day.isoformat()}"
            if self.store.get_occasion(done)[0]:
                continue
            read = [
                self._day_events(eid, start, start + timedelta(days=1), family=family, ha_ok=True)
                for eid, family in self._calendars_of(person.person_id)
            ]
            if any(status == "unread" for status, _ in read):
                continue  # tried again next minute, until midnight
            plans = [*(p for _, events in read for p in events), *self._person_today_reminders(person.person_id, day)]
            if plans:
                self._enqueue_for(
                    [person],
                    occasion_key=f"tomorrow:{day.isoformat()}",
                    kind="tomorrow",
                    text=notice_texts.tomorrow(day, plans),
                    valid_until=start,
                )
            self.store.save_occasion(done, active=True, since_iso="", episode=0, meta={})

    def _coming_events(self, entity_id: str, now: datetime, *, family: bool) -> list[notice_texts.Plan] | None:
        """Kept in memory and read again now and then, as Home Assistant's calendar trigger does; None until once read."""
        read_at, plans = self._calendar_cache.get(entity_id, (None, None))
        if read_at is None or now - read_at >= _CALENDAR_REREAD:
            status, fresh = self._day_events(entity_id, now, now + timedelta(days=1), family=family, ha_ok=True)
            plans = fresh if status == "ok" else plans
            self._calendar_cache[entity_id] = (now, plans)
        return plans

    def _eval_event_soon(self, now: datetime, members: Sequence[PersonRecord]) -> None:
        for person in self.store.enabled_people_for("event_soon", members):
            read = [self._coming_events(eid, now, family=family) for eid, family in self._calendars_of(person.person_id)]
            plans = [p for events in read for p in events or ()]
            # One that was taken out or moved while WhatsApp was away must not go out any more.
            if None not in read:
                self.store.cancel_unsent("event_soon:", prefix=True, person_id=person.person_id)
            for plan in plans:
                if plan.all_day or plan.start <= now:
                    continue
                key = f"event_soon:{plan.start.isoformat(timespec='minutes')}:{plan.title}"
                seen = _parse_ha_dt(self.store.get_occasion(f"seen:{key}")[1])
                if seen is None:
                    seen = now
                    self.store.save_occasion(f"seen:{key}", active=False, since_iso=now.isoformat(timespec="seconds"), episode=0, meta={})
                if plan.start - seen >= _EVENT_LEAD and plan.start - now <= _EVENT_LEAD:
                    self._enqueue_for(
                        [person], occasion_key=key, kind="event_soon", text=notice_texts.event_soon(plan), valid_until=plan.start
                    )

    def _eval_shopping_leave(
        self, now: datetime, members: Sequence[PersonRecord], ha_ok: bool, states_by_id: dict[str, dict[str, Any]]
    ) -> None:
        people = self.store.enabled_people_for("shopping_leave", members)
        if not ha_ok or self.list_store is None or self.location_store is None:
            return
        for person in people:
            obj = states_by_id.get(self.location_store.entity(person.person_id).strip().lower()) or {}
            state = str(obj.get("state") or "").strip().lower()
            if state in _UNAVAILABLE_STATES:
                continue
            key = f"shopping_leave:{person.person_id}"
            was_home = self.store.get_occasion(key)[0]
            if state == "home":
                if not was_home:
                    self.store.cancel_unsent("shopping_leave:", prefix=True, person_id=person.person_id)
                    self.store.save_occasion(key, active=True, since_iso="", episode=0, meta={})
                continue
            left = _parse_ha_dt(obj.get("last_changed"))
            if not was_home or left is None or now - left < _LEFT_FOR:
                continue
            to_buy = [str(r["text"]).strip() for r in self.list_store.list_items("shopping")[0] if str(r.get("text") or "").strip()]
            if to_buy and now - left <= _LEFT_IS_NEWS:
                self._enqueue_for(
                    [person],
                    occasion_key=f"shopping_leave:{left.isoformat(timespec='seconds')}",
                    kind="shopping_leave",
                    text=notice_texts.shopping_leave(to_buy),
                    valid_until=left + _LEFT_IS_NEWS,
                )
            self.store.save_occasion(key, active=False, since_iso="", episode=0, meta={})

    def _eval_shopping_month(self, now: datetime, members: Sequence[PersonRecord]) -> None:
        tomorrow = now.date() + timedelta(days=1)
        if self.list_store is None or now.hour < _SHOPPING_HOUR or (now.day != 15 and tomorrow.day != 1):
            return
        to_buy = [str(r["text"]).strip() for r in self.list_store.list_items("shopping")[0] if str(r.get("text") or "").strip()]
        self._enqueue_for(
            self._to("shopping_month", members),
            occasion_key=f"shopping_month:{now.date().isoformat()}",
            kind="shopping_month",
            text=notice_texts.shopping_month(to_buy, middle=now.day == 15),
            valid_until=datetime.combine(tomorrow, dt_time(0, 0), tzinfo=TZ_PLUS8),
        )

    def _eval_birthdays(self, now: datetime, members: Sequence[PersonRecord]) -> None:
        """Everybody hears of a coming birthday except the one whose birthday it is."""
        if not _BIRTHDAY_HOUR <= now.hour < 22:
            return
        others = self.store.enabled_people_for("birthday", members)
        for person in members:
            day = _next_birthday(person.birthday, now.date()) if person.birthday else None
            if day is None or (day - now.date()).days not in _BIRTHDAY_DAYS:
                continue
            self._enqueue_for(
                [p for p in others if p.person_id != person.person_id],
                occasion_key=f"birthday:{person.person_id}:{now.date().isoformat()}",
                kind="birthday",
                text=notice_texts.birthday(person.title, day, (day - now.date()).days),
                valid_until=now.replace(hour=22, minute=0, second=0, microsecond=0),
            )

    def _read_weather(self, now: datetime, ha_ok: bool) -> tuple[str, dict[str, Any] | None]:
        if not ha_ok or self.ha_client is None or not self.store.weather_entity_id:
            return "unread", None
        ws = WeatherService(ha_client=self.ha_client, entity_id=self.store.weather_entity_id, now_fn=lambda: now)
        facts = ws.today_facts()
        return ("unread" if facts is None else "ok"), facts

    def _day_events(
        self, entity_id: str, day_start: datetime, day_end: datetime, *, family: bool, ha_ok: bool
    ) -> tuple[str, list[notice_texts.Plan]]:
        if not entity_id:
            return "ok", []
        if not ha_ok or self.ha_client is None:
            return "unread", []
        try:
            raw = self.ha_client.get_calendar_events(
                entity_id, day_start.isoformat(timespec="seconds"), day_end.isoformat(timespec="seconds")
            )
        except HAError as exc:
            logger.warning("Failed reading calendar %s for notices: %s", entity_id, exc)
            return "unread", []

        items: list[notice_texts.Plan] = []
        for entry in raw:
            ev = _normalize_ha_event(entry)
            if ev is None or not (ev.interval_start < day_end and day_start < ev.interval_end):
                continue
            items.append(notice_texts.Plan(ev.interval_start, ev.title, ev.interval_end, all_day=ev.all_day, family=family))
        return "ok", items

    def _person_today_reminders(self, person_id: str, today: date) -> list[notice_texts.Plan]:
        if self.reminder_store is None:
            return []
        out: list[notice_texts.Plan] = []
        for row in self.reminder_store.list_all_rows():
            if row.get("status") != "active":
                continue
            for_id = str(row.get("for_id") or "").strip()
            owner_id = str(row.get("owner_person_id") or "").strip()
            if not ((for_id == person_id) or (owner_id == person_id and not for_id)):
                continue
            fire_dt = parse_iso_plus8(row.get("next_fire_at"))
            if fire_dt is not None and fire_dt.date() == today:
                out.append(notice_texts.Plan(fire_dt, str(row["text"]), reminder=True))
        return out

    def _person_expiring_docs(self, person_id: str, today: date, docs: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for doc in docs:
            if str(doc.get("visibility") or "private") == "private" and str(doc.get("owner_person_id") or "") != person_id:
                continue
            label = str(doc.get("safe_label") or doc.get("title") or doc.get("doc_id") or "证件").strip()
            for exp_iso in detect_expiry_dates(str(doc.get("extracted_text") or "")):
                try:
                    exp_date = date.fromisoformat(exp_iso)
                except ValueError:
                    continue
                days_left = (exp_date - today).days
                if 0 <= days_left <= 7:
                    stage = "7d"
                elif 7 < days_left <= 30:
                    stage = "30d"
                else:
                    continue
                out.append(
                    (
                        f"doc_expiry:{doc['doc_id']}:{exp_iso}:{stage}",
                        notice_texts.paper_expires(label, exp_date, days_left),
                    )
                )
        return out


class NoticeScheduler:
    """Fixed-interval scheduler plus HA WebSocket doorbell listener with auto-reconnect."""

    def __init__(
        self,
        *,
        service: NoticeService,
        now_fn: Callable[[], datetime] | None = None,
        every_minute: Callable[[], None] | None = None,
        ws_reconnect_delay: float = 2.0,
        round_seconds: float = DEFAULT_ROUND_SECONDS,
    ) -> None:
        self.service = service
        self.every_minute = every_minute
        self._now_fn = now_fn
        self._ws_reconnect_delay = float(ws_reconnect_delay)
        self._round_seconds = float(round_seconds)
        self.service.round_seconds = self._round_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws_thread: threading.Thread | None = None
        self._active_ws: _SimpleWebSocket | None = None
        self._state_lock = threading.Lock()

    def _now(self) -> datetime:
        return now_plus8(self._now_fn) if self._now_fn is not None else self.service._now()

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, name="butler-notice-scheduler", daemon=True)
            self._thread.start()
            if isinstance(self.service.ha_client, HAClient):
                self._ws_thread = threading.Thread(target=self._ws_loop, name="butler-notice-doorbell-ws", daemon=True)
                self._ws_thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        with self._state_lock:
            self._stop_event.set()
            ws, th, wth = self._active_ws, self._thread, self._ws_thread
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        for t in (th, wth):
            if t is not None and t.is_alive() and threading.current_thread() is not t:
                t.join(timeout=timeout)
        with self._state_lock:
            if self._thread is th and (th is None or not th.is_alive()):
                self._thread = None
            if self._ws_thread is wth and (wth is None or not wth.is_alive()):
                self._ws_thread = None

    def tick(self) -> int:
        return self.service.tick()

    def _loop(self) -> None:
        try:
            self.tick()
        except Exception:
            logger.exception("Initial notice tick failed")

        step = timedelta(seconds=self._round_seconds)
        next_target = self._now().replace(second=0, microsecond=0) + step

        while not self._stop_event.is_set():
            now = self._now()
            if now >= next_target:
                try:
                    self.tick()
                except Exception:
                    logger.exception("Scheduled notice tick failed")
                if self.every_minute is not None:
                    try:
                        self.every_minute()
                    except Exception:
                        logger.exception("Notice every_minute hook failed")
                next_target = max(next_target + step, self._now().replace(second=0, microsecond=0) + step)
            else:
                self._stop_event.wait(timeout=max(0.01, min((next_target - now).total_seconds(), 1.0)))

    def _ws_loop(self) -> None:
        ha = self.service.ha_client
        if not isinstance(ha, HAClient):
            return
        auth_error_logged = False
        while not self._stop_event.is_set():
            if not self.service.store.doorbell_entities:
                self._stop_event.wait(timeout=2.0)
                continue
            ws: _SimpleWebSocket | None = None
            try:
                host, port, ws_path, use_tls = ha._ws_endpoint()
                ws = _SimpleWebSocket(host=host, port=port, path=ws_path, use_tls=use_tls, timeout=30.0, scrub=ha._scrub)
                with self._state_lock:
                    if self._stop_event.is_set():
                        return
                    self._active_ws = ws
                ws.connect()
                first = ws.recv_json()
                if not isinstance(first, dict) or first.get("type") != "auth_required":
                    raise HAInvalidResponseError("WebSocket did not send auth_required")
                ws.send_json({"type": "auth", "access_token": ha._token})
                auth_reply = ws.recv_json()
                if not isinstance(auth_reply, dict) or auth_reply.get("type") != "auth_ok":
                    if isinstance(auth_reply, dict) and auth_reply.get("type") == "auth_invalid":
                        raise HAAuthError("WebSocket authentication failed")
                    raise HAInvalidResponseError("WebSocket unexpected auth reply")
                auth_error_logged = False
                ws.send_json({"id": 1, "type": "subscribe_events", "event_type": "state_changed"})
                while not self._stop_event.is_set():
                    msg = ws.recv_json()
                    if not isinstance(msg, dict) or msg.get("type") != "event":
                        continue
                    data = (msg.get("event") or {}).get("data") if isinstance(msg.get("event"), dict) else None
                    if isinstance(data, dict):
                        eid = str(data.get("entity_id") or "").strip().lower()
                        new_state = data.get("new_state")
                        if eid and isinstance(new_state, dict):
                            self.service.on_state_changed(eid, new_state)
            except HAAuthError as exc:
                if not self._stop_event.is_set() and not auth_error_logged:
                    logger.error("Doorbell WebSocket authentication failed (token rejected): %s", exc)
                    auth_error_logged = True
                if not self._stop_event.is_set():
                    return
            except (HAConnectionError, HAInvalidResponseError, OSError) as exc:
                if not self._stop_event.is_set():
                    logger.debug("Doorbell WebSocket interrupted, reconnecting: %s", exc)
            except Exception:
                if not self._stop_event.is_set():
                    logger.exception("Doorbell WebSocket error, reconnecting")
            finally:
                with self._state_lock:
                    if self._active_ws is ws:
                        self._active_ws = None
                if ws is not None:
                    ws.close()
            if not self._stop_event.is_set():
                self._stop_event.wait(timeout=self._ws_reconnect_delay)
