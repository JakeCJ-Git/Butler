"""Family and personal Google calendars through Home Assistant with mandatory read-back."""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .backend import LiveBackend
from .ha_client import (
    HAAuthError,
    HAClient,
    HAConnectionError,
    HAError,
    HAInvalidResponseError,
    HANotFoundError,
    HAServerError,
)
from .home_devices import resolve_caller_person
from .reminders import spoken_when

logger = logging.getLogger(__name__)

TZ_PLUS8 = timezone(timedelta(hours=8))

FEATURE_CREATE_EVENT = 1
FEATURE_DELETE_EVENT = 2
FEATURE_UPDATE_EVENT = 4

DEFAULT_CONFIRM_TIMEOUT_SECONDS = 5.0
DEFAULT_POLL_INTERVAL_SECONDS = 0.25

_CALENDAR_ENTITY_RE = re.compile(r"^calendar\.[a-z0-9_]+$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_OFFLINE_STATES = frozenset({"unavailable", "unknown", ""})

# Customer-facing messages (strictly NO ASCII Latin letters so LiveBackend keeps them intact).
_ERR_DENIED = "您没有权限查看或修改日历。"
_ERR_GROUP_PERSONAL = "群聊里只能查看或修改家庭日历，不能使用个人日历，请私聊我再操作。"
_ERR_FAMILY_UNMAPPED = "家庭日历还没有设置好，暂时用不了。"
_ERR_PERSONAL_UNMAPPED = "您的个人日历还没有设置好，暂时用不了。"
_ERR_WHOLE_SERIES = "这是一条重复日程的整个系列，管家不能修改或删除整个重复系列，请直接在日历应用里操作。"
_ERR_EVENT_NOT_FOUND = "没有找到这条日程，请先查看日历列表确认后再操作。"
_ERR_DELETED_NOT_FOUND = "没有找到可恢复的已删除日程，请先查看日历列表。"
_ERR_CREATE_UNCONFIRMED = "日程已经提交，但等了一会儿还没在日历里读回来，目前不确定是否记成功，请您打开日历确认一下。"
_ERR_DELETE_UNCONFIRMED = "删除请求已经发出，但等了一会儿这条日程还在，目前不确定是否删掉，请您打开日历确认一下。"
_ERR_UPDATE_CREATE_UNCONFIRMED = "新日程已经提交，但等了一会儿还没读回来，原来的日程没有删掉，请您打开日历确认一下。"
_ERR_UPDATE_DELETE_FAILED = "新日程建好了，但旧日程没删掉，目前日历里新旧两条日程同时存在，请您手动删掉旧的那一条。"
_ERR_RESTORE_UNCONFIRMED = "恢复请求已经提交，但等了一会儿还没在日历里读回来，目前不确定是否恢复成功，请您打开日历确认一下。"


@dataclass(frozen=True)
class CalendarMapping:
    scope: str  # "family" | "person:<person_id>"
    kind: str  # "family" | "personal"
    person_id: str  # "" for family
    entity_id: str


@dataclass(frozen=True)
class CalendarEventRef:
    short_id: str
    calendar_scope: str
    entity_id: str
    uid: str
    recurrence_id: str
    rrule: str
    title: str
    start_str: str
    end_str: str
    all_day: bool
    description: str = ""
    location: str = ""
    created_by_butler: bool = False


@dataclass(frozen=True)
class DeletedCalendarEvent:
    short_id: str
    calendar_scope: str
    entity_id: str
    orig_uid: str
    orig_recurrence_id: str
    was_recurring: bool
    title: str
    start_str: str
    end_str: str
    all_day: bool
    description: str = ""
    location: str = ""
    deleted_at: float = 0.0
    restored_at: float | None = None


@dataclass(frozen=True)
class AvailableCalendar:
    entity_id: str
    name: str
    state: str
    supported_features: int
    can_create: bool
    can_delete: bool
    can_update: bool
    available: bool

    def capability_label(self) -> str:
        if self.can_create and self.can_update and self.can_delete:
            return "可写入（新建/修改/删除）"
        if self.can_create and self.can_delete:
            return "可写入（新建/删除）"
        if self.can_create and self.can_update:
            return "可写入（新建/修改，不能删除）"
        if self.can_create:
            return "仅可新建（不能删除）"
        return "只读（不可写入）"


@dataclass(frozen=True)
class _ParsedSpan:
    title: str
    start_str: str
    end_str: str
    all_day: bool
    ha_start_date_time: str | None
    ha_end_date_time: str | None
    ha_start_date: str | None
    ha_end_date: str | None
    interval_start: datetime
    interval_end: datetime


@dataclass(frozen=True)
class _NormalizedHAEvent:
    uid: str
    recurrence_id: str
    rrule: str
    title: str
    start_str: str
    end_str: str
    all_day: bool
    description: str
    location: str
    interval_start: datetime
    interval_end: datetime


def _validate_calendar_entity(entity_id: str) -> str:
    eid = str(entity_id or "").strip().lower()
    if not _CALENDAR_ENTITY_RE.fullmatch(eid):
        raise ValueError(f"日历编号格式不对：{entity_id}（应类似 calendar.family）")
    return eid


def list_available_calendars(ha_client: HAClient) -> list[AvailableCalendar]:
    """Return every calendar.* entity reported by Home Assistant with write capability flags."""
    states = ha_client.get_states()
    items: list[AvailableCalendar] = []
    for st in states:
        eid = str(st.get("entity_id") or "").strip().lower()
        if not eid.startswith("calendar."):
            continue
        state_val = str(st.get("state") or "")
        attrs = st.get("attributes") if isinstance(st.get("attributes"), dict) else {}
        friendly = str(attrs.get("friendly_name") or eid).strip()
        raw_sf = attrs.get("supported_features")
        try:
            sf = int(raw_sf) if raw_sf is not None and not isinstance(raw_sf, bool) else 0
        except (TypeError, ValueError):
            sf = 0
        items.append(
            AvailableCalendar(
                entity_id=eid,
                name=friendly,
                state=state_val,
                supported_features=sf,
                can_create=bool(sf & FEATURE_CREATE_EVENT),
                can_delete=bool(sf & FEATURE_DELETE_EVENT),
                can_update=bool(sf & FEATURE_UPDATE_EVENT),
                available=state_val.strip().lower() not in _OFFLINE_STATES,
            )
        )
    items.sort(key=lambda c: c.entity_id)
    return items


class CalendarStore:
    """SQLite persistence for calendar mappings, short-id refs, and deleted-event backups."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        assert self._conn is not None
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS calendar_mappings (
                scope TEXT PRIMARY KEY,
                kind TEXT NOT NULL CHECK(kind IN ('family', 'personal')),
                person_id TEXT NOT NULL DEFAULT '',
                entity_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS calendar_short_id_seq (
                seq INTEGER PRIMARY KEY AUTOINCREMENT
            );
            CREATE TABLE IF NOT EXISTS calendar_event_refs (
                short_id TEXT PRIMARY KEY,
                calendar_scope TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                uid TEXT NOT NULL,
                recurrence_id TEXT NOT NULL DEFAULT '',
                rrule TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                start_str TEXT NOT NULL,
                end_str TEXT NOT NULL,
                all_day INTEGER NOT NULL DEFAULT 0,
                description TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                created_by_butler INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_cal_refs_scope_uid
                ON calendar_event_refs(calendar_scope, entity_id, uid, recurrence_id);
            CREATE TABLE IF NOT EXISTS calendar_deleted_events (
                short_id TEXT PRIMARY KEY,
                calendar_scope TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                orig_uid TEXT NOT NULL DEFAULT '',
                orig_recurrence_id TEXT NOT NULL DEFAULT '',
                was_recurring INTEGER NOT NULL DEFAULT 0,
                title TEXT NOT NULL,
                start_str TEXT NOT NULL,
                end_str TEXT NOT NULL,
                all_day INTEGER NOT NULL DEFAULT 0,
                description TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                deleted_at REAL NOT NULL,
                restored_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_cal_deleted_scope
                ON calendar_deleted_events(calendar_scope, restored_at, deleted_at DESC);
            """
        )
        self._conn.commit()

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("日历数据库已经关闭。")
        return self._conn

    @staticmethod
    def _row_to_mapping(row: sqlite3.Row) -> CalendarMapping:
        return CalendarMapping(
            scope=str(row["scope"]),
            kind=str(row["kind"]),
            person_id=str(row["person_id"] or ""),
            entity_id=str(row["entity_id"]),
        )

    @staticmethod
    def _row_to_ref(row: sqlite3.Row) -> CalendarEventRef:
        return CalendarEventRef(
            short_id=str(row["short_id"]),
            calendar_scope=str(row["calendar_scope"]),
            entity_id=str(row["entity_id"]),
            uid=str(row["uid"]),
            recurrence_id=str(row["recurrence_id"] or ""),
            rrule=str(row["rrule"] or ""),
            title=str(row["title"]),
            start_str=str(row["start_str"]),
            end_str=str(row["end_str"]),
            all_day=bool(row["all_day"]),
            description=str(row["description"] or ""),
            location=str(row["location"] or ""),
            created_by_butler=bool(row["created_by_butler"]),
        )

    @staticmethod
    def _row_to_deleted(row: sqlite3.Row) -> DeletedCalendarEvent:
        return DeletedCalendarEvent(
            short_id=str(row["short_id"]),
            calendar_scope=str(row["calendar_scope"]),
            entity_id=str(row["entity_id"]),
            orig_uid=str(row["orig_uid"] or ""),
            orig_recurrence_id=str(row["orig_recurrence_id"] or ""),
            was_recurring=bool(row["was_recurring"]),
            title=str(row["title"]),
            start_str=str(row["start_str"]),
            end_str=str(row["end_str"]),
            all_day=bool(row["all_day"]),
            description=str(row["description"] or ""),
            location=str(row["location"] or ""),
            deleted_at=float(row["deleted_at"]),
            restored_at=float(row["restored_at"]) if row["restored_at"] is not None else None,
        )

    def _upsert_mapping(self, scope: str, kind: str, person_id: str, entity_id: str) -> CalendarMapping:
        eid = _validate_calendar_entity(entity_id)
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            conn.execute(
                """
                INSERT INTO calendar_mappings (scope, kind, person_id, entity_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET
                    kind = excluded.kind,
                    person_id = excluded.person_id,
                    entity_id = excluded.entity_id,
                    updated_at = excluded.updated_at
                """,
                (scope, kind, person_id, eid, now, now),
            )
            conn.commit()
        return CalendarMapping(scope=scope, kind=kind, person_id=person_id, entity_id=eid)

    def set_family_calendar(self, entity_id: str) -> CalendarMapping:
        return self._upsert_mapping("family", "family", "", entity_id)

    def set_person_calendar(self, person_id: str, entity_id: str) -> CalendarMapping:
        pid = str(person_id or "").strip()
        if not pid:
            raise ValueError("成员编号不能为空。")
        return self._upsert_mapping(f"person:{pid}", "personal", pid, entity_id)

    def get_mapping(self, scope: str) -> CalendarMapping | None:
        key = str(scope or "").strip()
        if not key:
            return None
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute("SELECT * FROM calendar_mappings WHERE scope = ?", (key,)).fetchone()
            return self._row_to_mapping(row) if row is not None else None

    def get_family_calendar(self) -> str | None:
        m = self.get_mapping("family")
        return m.entity_id if m is not None else None

    def get_person_calendar(self, person_id: str) -> str | None:
        pid = str(person_id or "").strip()
        if not pid:
            return None
        m = self.get_mapping(f"person:{pid}")
        return m.entity_id if m is not None else None

    def list_mappings(self) -> list[CalendarMapping]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                """
                SELECT * FROM calendar_mappings
                ORDER BY CASE WHEN kind = 'family' THEN 0 ELSE 1 END, person_id ASC, scope ASC
                """
            ).fetchall()
            return [self._row_to_mapping(r) for r in rows]

    def _alloc_short_id_locked(self, conn: sqlite3.Connection, calendar_scope: str) -> str:
        cur = conn.execute("INSERT INTO calendar_short_id_seq DEFAULT VALUES")
        seq = int(cur.lastrowid)
        prefix = "ev_f" if calendar_scope == "family" else "ev_p"
        return f"{prefix}{seq}"

    def upsert_event_ref(
        self,
        calendar_scope: str,
        entity_id: str,
        *,
        uid: str,
        recurrence_id: str,
        rrule: str,
        title: str,
        start_str: str,
        end_str: str,
        all_day: bool,
        description: str = "",
        location: str = "",
        created_by_butler: bool = False,
        preferred_short_id: str | None = None,
    ) -> CalendarEventRef:
        now = time.time()
        uid_s = str(uid or "").strip()
        rec_s = str(recurrence_id or "").strip()
        rrule_s = str(rrule or "").strip()
        eid = str(entity_id or "").strip().lower()

        with self._lock:
            conn = self._conn_or_raise()
            short_id = ""
            keep_created = bool(created_by_butler)

            if preferred_short_id:
                existing_pref = conn.execute(
                    "SELECT calendar_scope, created_by_butler FROM calendar_event_refs WHERE short_id = ?",
                    (preferred_short_id,),
                ).fetchone()
                if existing_pref is None or str(existing_pref["calendar_scope"]) == calendar_scope:
                    short_id = preferred_short_id
                    if existing_pref is not None and existing_pref["created_by_butler"]:
                        keep_created = True

            if not short_id:
                row = None
                if uid_s and not rec_s and not rrule_s:
                    row = conn.execute(
                        """
                        SELECT short_id, created_by_butler FROM calendar_event_refs
                        WHERE calendar_scope = ? AND entity_id = ? AND uid = ? AND recurrence_id = '' AND rrule = ''
                        LIMIT 1
                        """,
                        (calendar_scope, eid, uid_s),
                    ).fetchone()
                elif uid_s:
                    row = conn.execute(
                        """
                        SELECT short_id, created_by_butler FROM calendar_event_refs
                        WHERE calendar_scope = ? AND entity_id = ? AND uid = ? AND recurrence_id = ? AND start_str = ?
                        LIMIT 1
                        """,
                        (calendar_scope, eid, uid_s, rec_s, start_str),
                    ).fetchone()
                else:
                    row = conn.execute(
                        """
                        SELECT short_id, created_by_butler FROM calendar_event_refs
                        WHERE calendar_scope = ? AND entity_id = ? AND title = ? AND start_str = ? AND end_str = ? AND all_day = ?
                        LIMIT 1
                        """,
                        (calendar_scope, eid, title, start_str, end_str, int(all_day)),
                    ).fetchone()
                if row is not None:
                    short_id = str(row["short_id"])
                    if row["created_by_butler"]:
                        keep_created = True
                else:
                    short_id = self._alloc_short_id_locked(conn, calendar_scope)

            conn.execute(
                """
                INSERT INTO calendar_event_refs (
                    short_id, calendar_scope, entity_id, uid, recurrence_id, rrule,
                    title, start_str, end_str, all_day, description, location,
                    created_by_butler, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(short_id) DO UPDATE SET
                    calendar_scope = excluded.calendar_scope,
                    entity_id = excluded.entity_id,
                    uid = excluded.uid,
                    recurrence_id = excluded.recurrence_id,
                    rrule = excluded.rrule,
                    title = excluded.title,
                    start_str = excluded.start_str,
                    end_str = excluded.end_str,
                    all_day = excluded.all_day,
                    description = excluded.description,
                    location = excluded.location,
                    created_by_butler = excluded.created_by_butler,
                    updated_at = excluded.updated_at
                """,
                (
                    short_id,
                    calendar_scope,
                    eid,
                    uid_s,
                    rec_s,
                    rrule_s,
                    title,
                    start_str,
                    end_str,
                    int(all_day),
                    description,
                    location,
                    int(keep_created),
                    now,
                ),
            )
            conn.commit()
        return CalendarEventRef(
            short_id=short_id,
            calendar_scope=calendar_scope,
            entity_id=eid,
            uid=uid_s,
            recurrence_id=rec_s,
            rrule=rrule_s,
            title=title,
            start_str=start_str,
            end_str=end_str,
            all_day=bool(all_day),
            description=description,
            location=location,
            created_by_butler=keep_created,
        )

    def get_event_ref(self, short_id: str, calendar_scope: str) -> CalendarEventRef | None:
        sid = str(short_id or "").strip()
        if not sid:
            return None
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                "SELECT * FROM calendar_event_refs WHERE short_id = ? AND calendar_scope = ?",
                (sid, calendar_scope),
            ).fetchone()
            return self._row_to_ref(row) if row is not None else None

    def delete_event_ref(self, short_id: str, calendar_scope: str) -> None:
        sid = str(short_id or "").strip()
        if not sid:
            return
        with self._lock:
            conn = self._conn_or_raise()
            conn.execute(
                "DELETE FROM calendar_event_refs WHERE short_id = ? AND calendar_scope = ?",
                (sid, calendar_scope),
            )
            conn.commit()

    def save_deleted_backup(self, ref: CalendarEventRef) -> DeletedCalendarEvent:
        now = time.time()
        was_rec = bool(ref.recurrence_id or ref.rrule)
        with self._lock:
            conn = self._conn_or_raise()
            conn.execute(
                """
                INSERT INTO calendar_deleted_events (
                    short_id, calendar_scope, entity_id, orig_uid, orig_recurrence_id,
                    was_recurring, title, start_str, end_str, all_day,
                    description, location, deleted_at, restored_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(short_id) DO UPDATE SET
                    calendar_scope = excluded.calendar_scope,
                    entity_id = excluded.entity_id,
                    orig_uid = excluded.orig_uid,
                    orig_recurrence_id = excluded.orig_recurrence_id,
                    was_recurring = excluded.was_recurring,
                    title = excluded.title,
                    start_str = excluded.start_str,
                    end_str = excluded.end_str,
                    all_day = excluded.all_day,
                    description = excluded.description,
                    location = excluded.location,
                    deleted_at = excluded.deleted_at,
                    restored_at = NULL
                """,
                (
                    ref.short_id,
                    ref.calendar_scope,
                    ref.entity_id,
                    ref.uid,
                    ref.recurrence_id,
                    int(was_rec),
                    ref.title,
                    ref.start_str,
                    ref.end_str,
                    int(ref.all_day),
                    ref.description,
                    ref.location,
                    now,
                ),
            )
            conn.commit()
        return DeletedCalendarEvent(
            short_id=ref.short_id,
            calendar_scope=ref.calendar_scope,
            entity_id=ref.entity_id,
            orig_uid=ref.uid,
            orig_recurrence_id=ref.recurrence_id,
            was_recurring=was_rec,
            title=ref.title,
            start_str=ref.start_str,
            end_str=ref.end_str,
            all_day=ref.all_day,
            description=ref.description,
            location=ref.location,
            deleted_at=now,
            restored_at=None,
        )

    def remove_deleted_backup(self, short_id: str, calendar_scope: str) -> None:
        sid = str(short_id or "").strip()
        if not sid:
            return
        with self._lock:
            conn = self._conn_or_raise()
            conn.execute(
                "DELETE FROM calendar_deleted_events WHERE short_id = ? AND calendar_scope = ?",
                (sid, calendar_scope),
            )
            conn.commit()

    def list_deleted(self, calendar_scope: str, limit: int = 20) -> list[DeletedCalendarEvent]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                """
                SELECT * FROM calendar_deleted_events
                WHERE calendar_scope = ? AND restored_at IS NULL
                ORDER BY deleted_at DESC, short_id ASC
                LIMIT ?
                """,
                (calendar_scope, max(1, int(limit))),
            ).fetchall()
            return [self._row_to_deleted(r) for r in rows]

    def get_deleted(self, short_id: str, calendar_scope: str) -> DeletedCalendarEvent | None:
        sid = str(short_id or "").strip()
        if not sid:
            return None
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                """
                SELECT * FROM calendar_deleted_events
                WHERE short_id = ? AND calendar_scope = ? AND restored_at IS NULL
                """,
                (sid, calendar_scope),
            ).fetchone()
            return self._row_to_deleted(row) if row is not None else None

    def mark_restored(self, short_id: str, calendar_scope: str) -> None:
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            conn.execute(
                """
                UPDATE calendar_deleted_events
                SET restored_at = ?
                WHERE short_id = ? AND calendar_scope = ?
                """,
                (now, str(short_id or "").strip(), calendar_scope),
            )
            conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


# ---------------------------------------------------------------------------
# Time / date parsing & normalization (+08:00)
# ---------------------------------------------------------------------------


def _parse_iso_dt_plus8(raw: str) -> datetime:
    text = str(raw or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_PLUS8)
    else:
        dt = dt.astimezone(TZ_PLUS8)
    return dt


def _covers_whole_days(start_s: str, end_s: str) -> bool:
    """Midnight to 23:59 (or to a later midnight) is how a model writes whole days."""
    try:
        start, end = _parse_iso_dt_plus8(start_s), _parse_iso_dt_plus8(end_s)
    except ValueError:
        return False
    return (start.hour, start.minute) == (0, 0) and end > start and (end.hour, end.minute) in ((0, 0), (23, 59))


def _end_with_same_length(ref: Any, new_start: str, all_day: bool) -> str:
    """Only the start was moved: the event keeps its length, as in a calendar app."""
    if all_day != ref.all_day:
        return "" if all_day else ref.end_str
    try:
        if all_day:
            length = date.fromisoformat(ref.end_str) - date.fromisoformat(ref.start_str)
            return (date.fromisoformat(new_start[:10]) + length).isoformat()
        length = _parse_iso_dt_plus8(ref.end_str) - _parse_iso_dt_plus8(ref.start_str)
        return (_parse_iso_dt_plus8(new_start) + length).isoformat()
    except ValueError:
        return ref.end_str


def _parse_span_for_write(
    *,
    title: str,
    start: str,
    end: str,
    all_day: bool | None,
) -> tuple[_ParsedSpan | None, str | None]:
    clean_title = str(title or "").strip()
    if not clean_title:
        return None, "日程标题不能为空。"
    start_s = str(start or "").strip()
    end_s = str(end or "").strip()
    if not start_s:
        return None, "缺少开始时间或日期。"

    if all_day is None:
        is_all_day = bool(_DATE_ONLY_RE.fullmatch(start_s)) and (
            not end_s or bool(_DATE_ONLY_RE.fullmatch(end_s))
        )
    else:
        is_all_day = bool(all_day)
    is_all_day = is_all_day or _covers_whole_days(start_s, end_s)

    if is_all_day:
        if not _DATE_ONLY_RE.fullmatch(start_s):
            try:
                start_d = _parse_iso_dt_plus8(start_s).date()
            except ValueError:
                return None, "全天日程的开始日期格式不对，请提供正确的日期。"
        else:
            try:
                start_d = date.fromisoformat(start_s)
            except ValueError:
                return None, "全天日程的开始日期无效。"

        if not end_s:
            end_d = start_d
        elif _DATE_ONLY_RE.fullmatch(end_s):
            try:
                end_d = date.fromisoformat(end_s)
            except ValueError:
                return None, "全天日程的结束日期无效。"
        else:
            try:
                end_dt = _parse_iso_dt_plus8(end_s)
            except ValueError:
                return None, "全天日程的结束日期格式不对，请提供正确的日期。"
            # Models sometimes send exclusive midnight-to-midnight ISO timestamps for all-day events
            # (e.g. 2026-12-24T00:00:00+08:00 -> 2026-12-25T00:00:00+08:00); treat exact 00:00:00 > start_d as exclusive.
            if (
                end_dt.hour == 0
                and end_dt.minute == 0
                and end_dt.second == 0
                and end_dt.date() > start_d
            ):
                end_d = end_dt.date() - timedelta(days=1)
            else:
                end_d = end_dt.date()

        if end_d < start_d:
            return None, "结束日期不能早于开始日期。"

        exclusive_end_d = end_d + timedelta(days=1)
        iv_start = datetime(start_d.year, start_d.month, start_d.day, 0, 0, 0, tzinfo=TZ_PLUS8)
        iv_end = datetime(exclusive_end_d.year, exclusive_end_d.month, exclusive_end_d.day, 0, 0, 0, tzinfo=TZ_PLUS8)
        return (
            _ParsedSpan(
                title=clean_title,
                start_str=start_d.isoformat(),
                end_str=end_d.isoformat(),
                all_day=True,
                ha_start_date_time=None,
                ha_end_date_time=None,
                ha_start_date=start_d.isoformat(),
                ha_end_date=exclusive_end_d.isoformat(),
                interval_start=iv_start,
                interval_end=iv_end,
            ),
            None,
        )

    if not end_s:
        return None, "定时日程需要同时给出开始时间和结束时间。"
    if _DATE_ONLY_RE.fullmatch(start_s) or _DATE_ONLY_RE.fullmatch(end_s):
        return None, "定时日程需要写明具体几点开始、几点结束；如果是全天安排请标记为全天。"
    try:
        start_dt = _parse_iso_dt_plus8(start_s)
        end_dt = _parse_iso_dt_plus8(end_s)
    except ValueError:
        return None, "时间格式不对，请提供正确的开始和结束时间。"
    if end_dt <= start_dt:
        return None, "结束时间必须晚于开始时间。"

    start_iso = start_dt.isoformat(timespec="seconds")
    end_iso = end_dt.isoformat(timespec="seconds")
    return (
        _ParsedSpan(
            title=clean_title,
            start_str=start_iso,
            end_str=end_iso,
            all_day=False,
            ha_start_date_time=start_iso,
            ha_end_date_time=end_iso,
            ha_start_date=None,
            ha_end_date=None,
            interval_start=start_dt,
            interval_end=end_dt,
        ),
        None,
    )


def _extract_ha_endpoint(raw: Any) -> tuple[bool, str]:
    """Return (is_date_only, value_str)."""
    if isinstance(raw, dict):
        if "date" in raw and raw["date"]:
            return True, str(raw["date"]).strip()
        if "dateTime" in raw and raw["dateTime"]:
            return False, str(raw["dateTime"]).strip()
        return False, ""
    text = str(raw or "").strip()
    if _DATE_ONLY_RE.fullmatch(text):
        return True, text
    return False, text


def _normalize_ha_event(raw: dict[str, Any]) -> _NormalizedHAEvent | None:
    s_is_date, s_raw = _extract_ha_endpoint(raw.get("start"))
    e_is_date, e_raw = _extract_ha_endpoint(raw.get("end"))
    if not s_raw:
        return None

    title = str(raw.get("summary") or "").strip()
    uid = str(raw.get("uid") or "").strip()
    rec_id = str(raw.get("recurrence_id") or "").strip()
    rrule = str(raw.get("rrule") or "").strip()
    desc = str(raw.get("description") or "")
    loc = str(raw.get("location") or "")

    if s_is_date or (e_is_date and _DATE_ONLY_RE.fullmatch(s_raw)):
        try:
            start_d = date.fromisoformat(s_raw)
            end_excl_d = date.fromisoformat(e_raw) if e_raw else (start_d + timedelta(days=1))
        except ValueError:
            return None
        end_incl_d = end_excl_d - timedelta(days=1)
        if end_incl_d < start_d:
            end_incl_d = start_d
        iv_start = datetime(start_d.year, start_d.month, start_d.day, 0, 0, 0, tzinfo=TZ_PLUS8)
        excl_d = end_incl_d + timedelta(days=1)
        iv_end = datetime(excl_d.year, excl_d.month, excl_d.day, 0, 0, 0, tzinfo=TZ_PLUS8)
        return _NormalizedHAEvent(
            uid=uid,
            recurrence_id=rec_id,
            rrule=rrule,
            title=title,
            start_str=start_d.isoformat(),
            end_str=end_incl_d.isoformat(),
            all_day=True,
            description=desc,
            location=loc,
            interval_start=iv_start,
            interval_end=iv_end,
        )

    if not e_raw:
        return None
    try:
        start_dt = _parse_iso_dt_plus8(s_raw)
        end_dt = _parse_iso_dt_plus8(e_raw)
    except ValueError:
        return None
    return _NormalizedHAEvent(
        uid=uid,
        recurrence_id=rec_id,
        rrule=rrule,
        title=title,
        start_str=start_dt.isoformat(timespec="seconds"),
        end_str=end_dt.isoformat(timespec="seconds"),
        all_day=False,
        description=desc,
        location=loc,
        interval_start=start_dt,
        interval_end=end_dt,
    )


def _span_from_ref(start_str: str, end_str: str, all_day: bool) -> tuple[datetime, datetime]:
    if all_day:
        sd = date.fromisoformat(start_str)
        ed = date.fromisoformat(end_str)
        excl = ed + timedelta(days=1)
        return (
            datetime(sd.year, sd.month, sd.day, 0, 0, 0, tzinfo=TZ_PLUS8),
            datetime(excl.year, excl.month, excl.day, 0, 0, 0, tzinfo=TZ_PLUS8),
        )
    return _parse_iso_dt_plus8(start_str), _parse_iso_dt_plus8(end_str)


def _query_window_for_interval(iv_start: datetime, iv_end: datetime) -> tuple[str, str]:
    q_start = (iv_start - timedelta(days=1)).isoformat(timespec="seconds")
    q_end = (iv_end + timedelta(days=1)).isoformat(timespec="seconds")
    return q_start, q_end


def _parse_list_range(
    range_start: str,
    range_end: str,
    now_dt: datetime,
) -> tuple[tuple[str, str] | None, str | None]:
    rs = str(range_start or "").strip()
    re_ = str(range_end or "").strip()
    today_start = datetime(now_dt.year, now_dt.month, now_dt.day, 0, 0, 0, tzinfo=TZ_PLUS8)

    if not rs:
        start_dt = today_start
    elif _DATE_ONLY_RE.fullmatch(rs):
        try:
            d = date.fromisoformat(rs)
        except ValueError:
            return None, "查询开始日期无效。"
        start_dt = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=TZ_PLUS8)
    else:
        try:
            start_dt = _parse_iso_dt_plus8(rs)
        except ValueError:
            return None, "查询开始时间格式不对。"

    if not re_:
        if rs:
            end_dt = start_dt + timedelta(days=30)
        else:
            end_dt = today_start + timedelta(days=30, hours=23, minutes=59, seconds=59)
    elif _DATE_ONLY_RE.fullmatch(re_):
        try:
            d = date.fromisoformat(re_)
        except ValueError:
            return None, "查询结束日期无效。"
        next_d = d + timedelta(days=1)
        end_dt = datetime(next_d.year, next_d.month, next_d.day, 0, 0, 0, tzinfo=TZ_PLUS8)
    else:
        try:
            end_dt = _parse_iso_dt_plus8(re_)
        except ValueError:
            return None, "查询结束时间格式不对。"

    if end_dt <= start_dt:
        return None, "查询结束时间必须晚于开始时间。"
    return (start_dt.isoformat(timespec="seconds"), end_dt.isoformat(timespec="seconds")), None


def _event_identity_key(ev: _NormalizedHAEvent) -> tuple[str, str, str, str, str]:
    return (ev.uid, ev.recurrence_id, ev.start_str, ev.end_str, ev.title)


def _matches_span(ev: _NormalizedHAEvent, span: _ParsedSpan) -> bool:
    return (
        ev.title == span.title
        and ev.start_str == span.start_str
        and ev.end_str == span.end_str
        and ev.all_day == span.all_day
    )


def _matches_target_ref(ev: _NormalizedHAEvent, uid: str, recurrence_id: str) -> bool:
    if not uid:
        return False
    if ev.uid != uid:
        return False
    if recurrence_id:
        return ev.recurrence_id == recurrence_id
    return True


def _overlaps(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    return a_start < b_end and b_start < a_end


def spoken_span(start_str: str, end_str: str, all_day: bool, now: datetime) -> str:
    """Day and time of an event in plain Chinese, ready to be copied into a reply."""
    start, end = _span_from_ref(start_str, end_str, all_day)
    if all_day:
        first, last = (spoken_when(d, now).rsplit(" ", 1)[0] for d in (start, end - timedelta(days=1)))
        return f"{first}全天" if first == last else f"{first}到{last}全天"
    if start.date() == end.date():
        return f"{spoken_when(start, now)} 到 {end:%H:%M}"
    return f"{spoken_when(start, now)} 到 {spoken_when(end, now)}"


def _public_event_dict(
    short_id: str,
    *,
    title: str,
    start_str: str,
    end_str: str,
    all_day: bool,
    recurring: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "event_id": short_id,
        "title": title,
        "start": start_str,
        "end": end_str,
        "all_day": bool(all_day),
    }
    if recurring:
        out["recurring"] = True
    return out


def _translate_ha_error(exc: HAError, action_verb: str) -> str:
    if isinstance(exc, HAAuthError):
        return f"日历系统授权失败，密钥可能不对，{action_verb}。"
    if isinstance(exc, HAConnectionError):
        return f"暂时连不上日历系统，{action_verb}，请稍后再试。"
    if isinstance(exc, HANotFoundError):
        return f"在日历系统里找不到这个日历，{action_verb}。"
    if isinstance(exc, HAServerError):
        return f"日历系统或谷歌日历暂时出错，{action_verb}，请稍后再试。"
    if isinstance(exc, HAInvalidResponseError):
        return f"日历系统返回的数据不对，{action_verb}，请稍后再试。"
    return f"日历操作没有成功，{action_verb}，请稍后再试。"


# ---------------------------------------------------------------------------
# Live tool service
# ---------------------------------------------------------------------------


class CalendarService:
    """Connects Butler's calendar_manage tool to Home Assistant Google calendars."""

    def __init__(
        self,
        *,
        ha_client: HAClient,
        calendar_store: CalendarStore,
        backend: LiveBackend,
        confirm_timeout_seconds: float = DEFAULT_CONFIRM_TIMEOUT_SECONDS,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if confirm_timeout_seconds <= 0:
            raise ValueError("confirm_timeout_seconds must be positive")
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be positive")
        self.ha_client = ha_client
        self.calendar_store = calendar_store
        self.backend = backend
        self.confirm_timeout_seconds = float(confirm_timeout_seconds)
        self.poll_interval_seconds = float(poll_interval_seconds)
        self._clock = clock or (lambda: datetime.now(tz=TZ_PLUS8))

    def _resolve_access_and_mapping(
        self,
        args: dict[str, Any],
    ) -> tuple[tuple[str, str, str] | None, dict[str, Any] | None]:
        """Return ((cal_name, scope, entity_id), None) or (None, error_result)."""
        person = resolve_caller_person(self.backend.person_registry, self.backend.caller)
        if person is None or person.role not in ("owner", "family"):
            return None, {"ok": False, "status": "denied", "error": _ERR_DENIED}

        cal_name = str(args.get("calendar") or "").strip().lower()
        if cal_name not in ("personal", "family"):
            return None, {"ok": False, "status": "invalid", "error": "请指定要使用个人日历还是家庭日历。"}

        if self.backend.chat_type != "dm" and cal_name == "personal":
            return None, {"ok": False, "status": "denied", "error": _ERR_GROUP_PERSONAL}

        if cal_name == "family":
            scope = "family"
            entity_id = self.calendar_store.get_family_calendar()
            if not entity_id:
                return None, {"ok": False, "status": "not_available", "error": _ERR_FAMILY_UNMAPPED}
        else:
            # Always use the verified caller's own calendar — never anything named in text/args.
            scope = f"person:{person.person_id}"
            entity_id = self.calendar_store.get_person_calendar(person.person_id)
            if not entity_id:
                return None, {"ok": False, "status": "not_available", "error": _ERR_PERSONAL_UNMAPPED}

        return (cal_name, scope, entity_id), None

    def _check_calendar_entity(
        self,
        entity_id: str,
        *,
        require_create: bool = False,
        require_delete: bool = False,
        action_verb: str = "没有写入任何内容",
    ) -> dict[str, Any] | None:
        try:
            st = self.ha_client.get_state(entity_id)
        except HAError as exc:
            logger.warning("calendar entity check failed for %s: %s", entity_id, exc)
            return {
                "ok": False,
                "status": "failed",
                "error": _translate_ha_error(exc, action_verb),
            }

        state_val = str(st.get("state") or "").strip().lower()
        if state_val in _OFFLINE_STATES:
            return {
                "ok": False,
                "status": "failed",
                "error": f"这个日历目前不可用，{action_verb}，请稍后再试。",
            }

        attrs = st.get("attributes") if isinstance(st.get("attributes"), dict) else {}
        raw_sf = attrs.get("supported_features")
        if raw_sf is not None and not isinstance(raw_sf, bool):
            try:
                sf = int(raw_sf)
            except (TypeError, ValueError):
                sf = None
            if sf is not None:
                if require_create and not (sf & FEATURE_CREATE_EVENT):
                    return {
                        "ok": False,
                        "status": "denied",
                        "error": f"这个日历没有开放新建权限，{action_verb}。",
                    }
                if require_delete and not (sf & FEATURE_DELETE_EVENT):
                    return {
                        "ok": False,
                        "status": "denied",
                        "error": f"这个日历没有开放删除权限，{action_verb}。",
                    }
        return None

    def _fetch_normalized_events(
        self,
        entity_id: str,
        q_start: str,
        q_end: str,
    ) -> list[_NormalizedHAEvent]:
        raw_events = self.ha_client.get_calendar_events(entity_id, q_start, q_end)
        out: list[_NormalizedHAEvent] = []
        for raw in raw_events:
            norm = _normalize_ha_event(raw)
            if norm is not None:
                out.append(norm)
        return out

    def _detect_conflicts(
        self,
        scope: str,
        entity_id: str,
        span: _ParsedSpan,
        existing_events: list[_NormalizedHAEvent],
        *,
        exclude_uid: str = "",
        exclude_recurrence_id: str = "",
        exclude_start_str: str = "",
    ) -> list[dict[str, Any]]:
        conflicts: list[dict[str, Any]] = []
        for ev in existing_events:
            if (
                exclude_uid
                and ev.uid == exclude_uid
                and ev.recurrence_id == exclude_recurrence_id
                and (not exclude_start_str or ev.start_str == exclude_start_str)
            ):
                continue
            if _overlaps(span.interval_start, span.interval_end, ev.interval_start, ev.interval_end):
                ref = self.calendar_store.upsert_event_ref(
                    scope,
                    entity_id,
                    uid=ev.uid,
                    recurrence_id=ev.recurrence_id,
                    rrule=ev.rrule,
                    title=ev.title,
                    start_str=ev.start_str,
                    end_str=ev.end_str,
                    all_day=ev.all_day,
                    description=ev.description,
                    location=ev.location,
                )
                conflicts.append(
                    _public_event_dict(
                        ref.short_id,
                        title=ev.title,
                        start_str=ev.start_str,
                        end_str=ev.end_str,
                        all_day=ev.all_day,
                        recurring=bool(ev.recurrence_id or ev.rrule),
                    )
                )
        return conflicts

    def _poll_for_created_event(
        self,
        entity_id: str,
        q_start: str,
        q_end: str,
        span: _ParsedSpan,
        before_events: list[_NormalizedHAEvent],
    ) -> _NormalizedHAEvent | None:
        before_keys = {_event_identity_key(ev) for ev in before_events}
        before_match_count = sum(1 for ev in before_events if _matches_span(ev, span))
        deadline = time.monotonic() + self.confirm_timeout_seconds
        while True:
            try:
                cur_events = self._fetch_normalized_events(entity_id, q_start, q_end)
                matching = [ev for ev in cur_events if _matches_span(ev, span)]
                new_matching = [ev for ev in matching if _event_identity_key(ev) not in before_keys]
                if new_matching:
                    return new_matching[0]
                if len(matching) > before_match_count:
                    return matching[-1]
            except HAError as exc:
                logger.warning("calendar create read-back poll failed for %s: %s", entity_id, exc)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(self.poll_interval_seconds, remaining))

    def _poll_for_deleted_event(
        self,
        entity_id: str,
        q_start: str,
        q_end: str,
        uid: str,
        recurrence_id: str,
    ) -> bool:
        deadline = time.monotonic() + self.confirm_timeout_seconds
        while True:
            try:
                cur_events = self._fetch_normalized_events(entity_id, q_start, q_end)
                if not any(_matches_target_ref(ev, uid, recurrence_id) for ev in cur_events):
                    return True
            except HAError as exc:
                logger.warning("calendar delete read-back poll failed for %s: %s", entity_id, exc)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(self.poll_interval_seconds, remaining))

    def _conflict_note(self, conflicts: list[dict[str, Any]], *, verb: str = "记好") -> str:
        titles = "、".join(c["title"] for c in conflicts[:3] if c.get("title"))
        extra = f"等 {len(conflicts)} 条" if len(conflicts) > 3 else ""
        if titles:
            return f"注意：这段时间和现有日程「{titles}」{extra}有重叠，不过还是已经帮您{verb}了。"
        return f"注意：这段时间和现有日程有重叠，不过还是已经帮您{verb}了。"

    def handle_calendar_manage(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._with_spoken_times(self._handle(args))

    def _handle(self, args: dict[str, Any]) -> dict[str, Any]:
        resolved, err = self._resolve_access_and_mapping(args)
        if err is not None:
            return err
        assert resolved is not None
        cal_name, scope, entity_id = resolved

        action = str(args.get("action") or "").strip().lower()
        if action == "list":
            return self._do_list(cal_name, scope, entity_id, args)
        if action == "create":
            return self._do_create(cal_name, scope, entity_id, args)
        if action == "delete":
            return self._do_delete(cal_name, scope, entity_id, args)
        if action == "update":
            return self._do_update(cal_name, scope, entity_id, args)
        if action == "restore":
            return self._do_restore(cal_name, scope, entity_id, args)
        return {"ok": False, "status": "invalid", "error": "不支持这个日历操作。"}

    def _with_spoken_times(self, result: dict[str, Any]) -> dict[str, Any]:
        now = self._clock()
        events = [result.get("event"), *(result.get("events") or []), *(result.get("deleted") or []), *(result.get("conflicts") or [])]
        for ev in events:
            if isinstance(ev, dict) and ev.get("start"):
                ev["when"] = spoken_span(ev["start"], ev["end"], bool(ev.get("all_day")), now)
        return result

    def _do_list(
        self,
        cal_name: str,
        scope: str,
        entity_id: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        check_err = self._check_calendar_entity(entity_id, action_verb="没有查到任何日程")
        if check_err is not None:
            return check_err

        rng, rng_err = _parse_list_range(
            str(args.get("range_start") or ""),
            str(args.get("range_end") or ""),
            self._clock(),
        )
        if rng_err is not None:
            return {"ok": False, "status": "invalid", "error": rng_err}
        assert rng is not None
        q_start, q_end = rng

        try:
            events = self._fetch_normalized_events(entity_id, q_start, q_end)
        except HAError as exc:
            logger.warning("calendar list failed for %s: %s", entity_id, exc)
            return {
                "ok": False,
                "status": "failed",
                "error": _translate_ha_error(exc, "没有查到任何日程"),
            }

        events.sort(key=lambda ev: (ev.interval_start, ev.interval_end, ev.title))
        out_events: list[dict[str, Any]] = []
        for ev in events:
            ref = self.calendar_store.upsert_event_ref(
                scope,
                entity_id,
                uid=ev.uid,
                recurrence_id=ev.recurrence_id,
                rrule=ev.rrule,
                title=ev.title,
                start_str=ev.start_str,
                end_str=ev.end_str,
                all_day=ev.all_day,
                description=ev.description,
                location=ev.location,
            )
            out_events.append(
                _public_event_dict(
                    ref.short_id,
                    title=ev.title,
                    start_str=ev.start_str,
                    end_str=ev.end_str,
                    all_day=ev.all_day,
                    recurring=bool(ev.recurrence_id or ev.rrule),
                )
            )

        res: dict[str, Any] = {"ok": True, "calendar": cal_name, "events": out_events}
        deleted = self.calendar_store.list_deleted(scope)
        if deleted:
            res["deleted"] = [
                _public_event_dict(
                    d.short_id,
                    title=d.title,
                    start_str=d.start_str,
                    end_str=d.end_str,
                    all_day=d.all_day,
                    recurring=d.was_recurring,
                )
                for d in deleted
            ]
        return res

    def _do_create(
        self,
        cal_name: str,
        scope: str,
        entity_id: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        raw_all_day = args["all_day"] if "all_day" in args and args["all_day"] is not None else None
        span, span_err = _parse_span_for_write(
            title=str(args.get("title") or ""),
            start=str(args.get("start") or ""),
            end=str(args.get("end") or ""),
            all_day=raw_all_day,
        )
        if span_err is not None:
            return {"ok": False, "status": "invalid", "error": span_err}
        assert span is not None

        check_err = self._check_calendar_entity(
            entity_id,
            require_create=True,
            action_verb="没有写入任何内容",
        )
        if check_err is not None:
            return check_err

        q_start, q_end = _query_window_for_interval(span.interval_start, span.interval_end)
        try:
            before_events = self._fetch_normalized_events(entity_id, q_start, q_end)
        except HAError as exc:
            logger.warning("calendar pre-create read failed for %s: %s", entity_id, exc)
            return {
                "ok": False,
                "status": "failed",
                "error": _translate_ha_error(exc, "没有写入任何内容"),
            }

        conflicts = self._detect_conflicts(scope, entity_id, span, before_events)

        try:
            self.ha_client.create_calendar_event(
                entity_id,
                summary=span.title,
                start_date_time=span.ha_start_date_time,
                end_date_time=span.ha_end_date_time,
                start_date=span.ha_start_date,
                end_date=span.ha_end_date,
            )
        except HAConnectionError as exc:
            logger.warning("no answer to a calendar create for %s, reading it back: %s", entity_id, exc)
        except HAError as exc:
            logger.warning("calendar create failed for %s: %s", entity_id, exc)
            return {
                "ok": False,
                "status": "failed",
                "error": _translate_ha_error(exc, "没有写入任何内容"),
            }

        matched = self._poll_for_created_event(entity_id, q_start, q_end, span, before_events)
        if matched is None:
            return {"ok": False, "status": "unconfirmed", "error": _ERR_CREATE_UNCONFIRMED}

        ref = self.calendar_store.upsert_event_ref(
            scope,
            entity_id,
            uid=matched.uid,
            recurrence_id=matched.recurrence_id,
            rrule=matched.rrule,
            title=matched.title,
            start_str=matched.start_str,
            end_str=matched.end_str,
            all_day=matched.all_day,
            description=matched.description,
            location=matched.location,
            created_by_butler=True,
        )
        res: dict[str, Any] = {
            "ok": True,
            "action": "create",
            "calendar": cal_name,
            "event_id": ref.short_id,
            "event": {
                "title": ref.title,
                "start": ref.start_str,
                "end": ref.end_str,
                "all_day": ref.all_day,
            },
        }
        if conflicts:
            res["conflicts"] = conflicts
            res["note"] = self._conflict_note(conflicts, verb="记好")
        return res

    def _do_delete(
        self,
        cal_name: str,
        scope: str,
        entity_id: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        short_id = str(args.get("event_id") or "").strip()
        ref = self.calendar_store.get_event_ref(short_id, scope)
        if ref is None:
            return {"ok": False, "status": "not_found", "error": _ERR_EVENT_NOT_FOUND}
        if ref.rrule and not ref.recurrence_id:
            return {"ok": False, "status": "denied", "error": _ERR_WHOLE_SERIES}

        check_err = self._check_calendar_entity(
            entity_id,
            require_delete=True,
            action_verb="没有删掉任何内容",
        )
        if check_err is not None:
            return check_err

        iv_start, iv_end = _span_from_ref(ref.start_str, ref.end_str, ref.all_day)
        q_start, q_end = _query_window_for_interval(iv_start, iv_end)

        # Always save a backup copy BEFORE calling HA delete.
        self.calendar_store.save_deleted_backup(ref)

        try:
            # Never pass recurrence_range — only the single chosen occurrence is deleted.
            self.ha_client.delete_calendar_event(
                entity_id,
                uid=ref.uid,
                recurrence_id=ref.recurrence_id or None,
            )
        except HAConnectionError as exc:
            logger.warning("no answer to a calendar delete for %s, reading it back: %s", entity_id, exc)
        except HAError as exc:
            logger.warning("calendar delete failed for %s uid=%s: %s", entity_id, ref.uid, exc)
            self.calendar_store.remove_deleted_backup(ref.short_id, scope)
            return {
                "ok": False,
                "status": "failed",
                "error": _translate_ha_error(exc, "没有删掉任何内容"),
            }

        gone = self._poll_for_deleted_event(entity_id, q_start, q_end, ref.uid, ref.recurrence_id)
        if not gone:  # the copy stays: the event may still disappear later
            return {"ok": False, "status": "unconfirmed", "error": _ERR_DELETE_UNCONFIRMED}

        self.calendar_store.delete_event_ref(ref.short_id, scope)
        res: dict[str, Any] = {
            "ok": True,
            "action": "delete",
            "calendar": cal_name,
            "event_id": ref.short_id,
            "event": {
                "title": ref.title,
                "start": ref.start_str,
                "end": ref.end_str,
                "all_day": ref.all_day,
            },
        }
        if ref.recurrence_id:
            res["note"] = "只删除了这一次重复日程，其余重复场次保持不变。"
        return res

    def _do_update(
        self,
        cal_name: str,
        scope: str,
        entity_id: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        short_id = str(args.get("event_id") or "").strip()
        ref = self.calendar_store.get_event_ref(short_id, scope)
        if ref is None:
            return {"ok": False, "status": "not_found", "error": _ERR_EVENT_NOT_FOUND}
        if ref.rrule and not ref.recurrence_id:
            return {"ok": False, "status": "denied", "error": _ERR_WHOLE_SERIES}

        new_title = str(args["title"]).strip() if "title" in args and args["title"] is not None else ref.title
        new_start = str(args["start"]).strip() if "start" in args and args["start"] is not None else ref.start_str
        new_all_day = bool(args["all_day"]) if "all_day" in args and args["all_day"] is not None else ref.all_day
        asked_start = new_start
        if args.get("end") and new_start == asked_start:
            new_end = str(args["end"]).strip()
        elif args.get("start"):
            new_end = _end_with_same_length(ref, new_start, new_all_day)
        else:
            new_end = ref.end_str

        span, span_err = _parse_span_for_write(
            title=new_title,
            start=new_start,
            end=new_end,
            all_day=new_all_day,
        )
        if span_err is not None:
            return {"ok": False, "status": "invalid", "error": span_err}
        assert span is not None

        check_err = self._check_calendar_entity(
            entity_id,
            require_create=True,
            require_delete=True,
            action_verb="原来的日程没有改动",
        )
        if check_err is not None:
            return check_err

        old_iv_start, old_iv_end = _span_from_ref(ref.start_str, ref.end_str, ref.all_day)
        old_q_start, old_q_end = _query_window_for_interval(old_iv_start, old_iv_end)
        new_q_start, new_q_end = _query_window_for_interval(span.interval_start, span.interval_end)

        if (
            span.title == ref.title
            and span.start_str == ref.start_str
            and span.end_str == ref.end_str
            and span.all_day == ref.all_day
        ):
            try:
                cur = self._fetch_normalized_events(entity_id, old_q_start, old_q_end)
            except HAError as exc:
                return {
                    "ok": False,
                    "status": "failed",
                    "error": _translate_ha_error(exc, "原来的日程没有改动"),
                }
            if not any(_matches_target_ref(ev, ref.uid, ref.recurrence_id) for ev in cur):
                return {"ok": False, "status": "not_found", "error": _ERR_EVENT_NOT_FOUND}
            return {
                "ok": True,
                "action": "update",
                "calendar": cal_name,
                "event_id": ref.short_id,
                "already": True,
                "event": {
                    "title": ref.title,
                    "start": ref.start_str,
                    "end": ref.end_str,
                    "all_day": ref.all_day,
                },
            }

        try:
            before_new = self._fetch_normalized_events(entity_id, new_q_start, new_q_end)
        except HAError as exc:
            logger.warning("calendar pre-update read failed for %s: %s", entity_id, exc)
            return {
                "ok": False,
                "status": "failed",
                "error": _translate_ha_error(exc, "原来的日程没有改动"),
            }

        conflicts = self._detect_conflicts(
            scope,
            entity_id,
            span,
            before_new,
            exclude_uid=ref.uid,
            exclude_recurrence_id=ref.recurrence_id,
            exclude_start_str=ref.start_str,
        )

        # Phase A: Create the new event FIRST.
        try:
            self.ha_client.create_calendar_event(
                entity_id,
                summary=span.title,
                start_date_time=span.ha_start_date_time,
                end_date_time=span.ha_end_date_time,
                start_date=span.ha_start_date,
                end_date=span.ha_end_date,
                description=ref.description or None,
                location=ref.location or None,
            )
        except HAConnectionError as exc:
            logger.warning("no answer to a calendar create for %s, reading it back: %s", entity_id, exc)
        except HAError as exc:
            logger.warning("calendar update create phase failed for %s: %s", entity_id, exc)
            return {
                "ok": False,
                "status": "failed",
                "error": _translate_ha_error(exc, "原来的日程没有改动"),
            }

        # Phase B: Confirm the new event exists in HA before touching the old one.
        matched = self._poll_for_created_event(entity_id, new_q_start, new_q_end, span, before_new)
        if matched is None:
            return {"ok": False, "status": "unconfirmed", "error": _ERR_UPDATE_CREATE_UNCONFIRMED}

        temp_ref = self.calendar_store.upsert_event_ref(
            scope,
            entity_id,
            uid=matched.uid,
            recurrence_id=matched.recurrence_id,
            rrule=matched.rrule,
            title=matched.title,
            start_str=matched.start_str,
            end_str=matched.end_str,
            all_day=matched.all_day,
            description=matched.description,
            location=matched.location,
            created_by_butler=True,
        )

        # Phase C: Delete the old event (single occurrence if recurring).
        try:
            self.ha_client.delete_calendar_event(
                entity_id,
                uid=ref.uid,
                recurrence_id=ref.recurrence_id or None,
            )
        except HAConnectionError as exc:
            logger.warning("no answer to a calendar delete for %s, reading it back: %s", entity_id, exc)
        except HAError as exc:
            logger.warning(
                "calendar update delete phase failed for %s old_uid=%s new_uid=%s: %s",
                entity_id,
                ref.uid,
                matched.uid,
                exc,
            )
            return {
                "ok": False,
                "status": "partial",
                "error": _ERR_UPDATE_DELETE_FAILED,
            }

        gone = self._poll_for_deleted_event(entity_id, old_q_start, old_q_end, ref.uid, ref.recurrence_id)
        if not gone:
            logger.warning(
                "calendar update delete phase unconfirmed for %s old_uid=%s new_uid=%s",
                entity_id,
                ref.uid,
                matched.uid,
            )
            return {
                "ok": False,
                "status": "partial",
                "error": _ERR_UPDATE_DELETE_FAILED,
            }

        # Phase D: Rebind the original short_id to the new HA event UID.
        if temp_ref.short_id != ref.short_id:
            self.calendar_store.delete_event_ref(temp_ref.short_id, scope)
        final_ref = self.calendar_store.upsert_event_ref(
            scope,
            entity_id,
            uid=matched.uid,
            recurrence_id=matched.recurrence_id,
            rrule=matched.rrule,
            title=matched.title,
            start_str=matched.start_str,
            end_str=matched.end_str,
            all_day=matched.all_day,
            description=matched.description,
            location=matched.location,
            created_by_butler=True,
            preferred_short_id=ref.short_id,
        )

        res: dict[str, Any] = {
            "ok": True,
            "action": "update",
            "calendar": cal_name,
            "event_id": final_ref.short_id,
            "event": {
                "title": final_ref.title,
                "start": final_ref.start_str,
                "end": final_ref.end_str,
                "all_day": final_ref.all_day,
            },
        }
        notes: list[str] = []
        if conflicts:
            res["conflicts"] = conflicts
            notes.append(self._conflict_note(conflicts, verb="改好"))
        if ref.recurrence_id:
            notes.append("只修改了这一次重复日程，其余重复场次保持不变。")
        if notes:
            res["note"] = " ".join(notes)
        return res

    def _do_restore(
        self,
        cal_name: str,
        scope: str,
        entity_id: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        short_id = str(args.get("event_id") or "").strip()
        backup = self.calendar_store.get_deleted(short_id, scope)
        if backup is None:
            return {"ok": False, "status": "not_found", "error": _ERR_DELETED_NOT_FOUND}

        span, span_err = _parse_span_for_write(
            title=backup.title,
            start=backup.start_str,
            end=backup.end_str,
            all_day=backup.all_day,
        )
        if span_err is not None:
            return {"ok": False, "status": "invalid", "error": span_err}
        assert span is not None

        check_err = self._check_calendar_entity(
            entity_id,
            require_create=True,
            action_verb="没有恢复成功",
        )
        if check_err is not None:
            return check_err

        q_start, q_end = _query_window_for_interval(span.interval_start, span.interval_end)
        try:
            before_events = self._fetch_normalized_events(entity_id, q_start, q_end)
        except HAError as exc:
            logger.warning("calendar pre-restore read failed for %s: %s", entity_id, exc)
            return {
                "ok": False,
                "status": "failed",
                "error": _translate_ha_error(exc, "没有恢复成功"),
            }

        conflicts = self._detect_conflicts(scope, entity_id, span, before_events)

        try:
            self.ha_client.create_calendar_event(
                entity_id,
                summary=span.title,
                start_date_time=span.ha_start_date_time,
                end_date_time=span.ha_end_date_time,
                start_date=span.ha_start_date,
                end_date=span.ha_end_date,
                description=backup.description or None,
                location=backup.location or None,
            )
        except HAConnectionError as exc:
            logger.warning("no answer to a calendar create for %s, reading it back: %s", entity_id, exc)
        except HAError as exc:
            logger.warning("calendar restore failed for %s: %s", entity_id, exc)
            return {
                "ok": False,
                "status": "failed",
                "error": _translate_ha_error(exc, "没有恢复成功"),
            }

        matched = self._poll_for_created_event(entity_id, q_start, q_end, span, before_events)
        if matched is None:
            return {"ok": False, "status": "unconfirmed", "error": _ERR_RESTORE_UNCONFIRMED}

        self.calendar_store.mark_restored(backup.short_id, scope)
        ref = self.calendar_store.upsert_event_ref(
            scope,
            entity_id,
            uid=matched.uid,
            recurrence_id=matched.recurrence_id,
            rrule=matched.rrule,
            title=matched.title,
            start_str=matched.start_str,
            end_str=matched.end_str,
            all_day=matched.all_day,
            description=matched.description,
            location=matched.location,
            created_by_butler=True,
            preferred_short_id=backup.short_id,
        )
        res: dict[str, Any] = {
            "ok": True,
            "action": "restore",
            "calendar": cal_name,
            "event_id": ref.short_id,
            "event": {
                "title": ref.title,
                "start": ref.start_str,
                "end": ref.end_str,
                "all_day": ref.all_day,
            },
        }
        if conflicts:
            res["conflicts"] = conflicts
            res["note"] = self._conflict_note(conflicts, verb="恢复")
        return res

    def readback_calendar_manage(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        """Mandatory LiveBackend read-back: re-read Home Assistant once to verify state."""
        resolved, err = self._resolve_access_and_mapping(args)
        if err is not None or resolved is None:
            return False
        _, scope, entity_id = resolved
        action = str(result.get("action") or args.get("action") or "").strip().lower()
        short_id = str(result.get("event_id") or args.get("event_id") or "").strip()
        if not short_id:
            return False

        try:
            if action in ("create", "update", "restore"):
                ref = self.calendar_store.get_event_ref(short_id, scope)
                if ref is None:
                    return False
                iv_start, iv_end = _span_from_ref(ref.start_str, ref.end_str, ref.all_day)
                q_start, q_end = _query_window_for_interval(iv_start, iv_end)
                events = self._fetch_normalized_events(entity_id, q_start, q_end)
                ev_info = result.get("event") if isinstance(result.get("event"), dict) else {}
                exp_title = str(ev_info.get("title") or ref.title)
                exp_start = str(ev_info.get("start") or ref.start_str)
                exp_end = str(ev_info.get("end") or ref.end_str)
                exp_all_day = bool(ev_info.get("all_day", ref.all_day))
                for ev in events:
                    if (
                        ev.title == exp_title
                        and ev.start_str == exp_start
                        and ev.end_str == exp_end
                        and ev.all_day == exp_all_day
                    ):
                        if not ref.uid or ev.uid == ref.uid:
                            return True
                return False

            if action == "delete":
                backup = self.calendar_store.get_deleted(short_id, scope)
                if backup is None:
                    return False
                iv_start, iv_end = _span_from_ref(backup.start_str, backup.end_str, backup.all_day)
                q_start, q_end = _query_window_for_interval(iv_start, iv_end)
                events = self._fetch_normalized_events(entity_id, q_start, q_end)
                return not any(
                    _matches_target_ref(ev, backup.orig_uid, backup.orig_recurrence_id)
                    for ev in events
                )
        except HAError:
            return False
        return False


def register_calendar_tools(backend: LiveBackend, service: CalendarService) -> None:
    backend.register(
        "calendar_manage",
        service.handle_calendar_manage,
        read_actions=("list",),
        readback=service.readback_calendar_manage,
    )
