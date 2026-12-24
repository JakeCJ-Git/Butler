"""Real SQLite-backed reminders, zero-drift recurrence math, handler, and minute scheduler."""

from __future__ import annotations

import calendar
import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .backend import LiveBackend
from .message_store import MessageStore
from .waha_adapter import _extract_wa_msg_id, _is_timeout_exc

logger = logging.getLogger(__name__)

TZ_PLUS8 = timezone(timedelta(hours=8))
_ISO_NO_SEC_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})(\+08:00)$")
WEEKDAYS_ORDER = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_TO_INT = {name: idx for idx, name in enumerate(WEEKDAYS_ORDER)}
WEEKDAY_ZH = {
    "mon": "周一",
    "tue": "周二",
    "wed": "周三",
    "thu": "周四",
    "fri": "周五",
    "sat": "周六",
    "sun": "周日",
}
VALID_FREQS = frozenset({"none", "daily", "weekly", "monthly", "yearly"})
_ISO_PLUS8_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?\+08:00$")


def now_plus8(now_fn: Callable[[], datetime] | None = None) -> datetime:
    """Return current time in +08:00 timezone."""
    dt = now_fn() if now_fn is not None else datetime.now(TZ_PLUS8)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_PLUS8)
    return dt.astimezone(TZ_PLUS8)


def parse_iso_plus8(raw: Any) -> datetime | None:
    """Parse an ISO 8601 +08:00 timestamp and normalize to minute granularity."""
    if not isinstance(raw, str):
        return None
    norm = _ISO_NO_SEC_RE.sub(r"\1:00\2", raw)
    if not _ISO_PLUS8_RE.match(norm):
        return None
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.utcoffset() != timedelta(hours=8):
        return None
    return dt.astimezone(TZ_PLUS8).replace(second=0, microsecond=0)


def format_iso_plus8(dt: datetime) -> str:
    """Format a datetime as ISO 8601 +08:00 at minute precision."""
    return dt.astimezone(TZ_PLUS8).replace(second=0, microsecond=0).isoformat(timespec="seconds")


def normalize_repeat(
    raw_repeat: Any,
    anchor_dt: datetime | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate and canonicalize a repeat rule; return (rule, plain_chinese_error)."""
    if raw_repeat is None:
        return {"freq": "none"}, None
    if not isinstance(raw_repeat, dict):
        return None, "重复规则格式不对，请重新说明。"
    freq = str(raw_repeat.get("freq") or "").strip().lower()
    if freq not in VALID_FREQS:
        return None, "不支持这个重复频率，目前只支持不重复、每天、每周、每月、每年。"
    if freq == "none":
        return {"freq": "none"}, None

    raw_interval = raw_repeat.get("interval", 1)
    if isinstance(raw_interval, bool) or not isinstance(raw_interval, int) or raw_interval < 1:
        return None, "重复间隔必须是大于等于一的整数。"

    if freq == "weekly":
        raw_wds = raw_repeat.get("weekdays")
        if raw_wds is None:
            sorted_wds = [WEEKDAYS_ORDER[anchor_dt.weekday()]] if anchor_dt is not None else []
        elif not isinstance(raw_wds, list):
            return None, "每周重复的星期格式不对，请重新说明。"
        else:
            seen: set[str] = set()
            for item in raw_wds:
                w = str(item or "").strip().lower()
                if w not in WEEKDAY_TO_INT:
                    return None, "每周重复的星期填写不对，请重新说明。"
                seen.add(w)
            if not seen:
                sorted_wds = [WEEKDAYS_ORDER[anchor_dt.weekday()]] if anchor_dt is not None else []
            else:
                sorted_wds = sorted(seen, key=lambda w: WEEKDAY_TO_INT[w])
        return {"freq": "weekly", "interval": raw_interval, "weekdays": sorted_wds}, None

    return {"freq": freq, "interval": raw_interval}, None


def describe_repeat(repeat: dict[str, Any], anchor_dt: datetime) -> str:
    """Return a plain Chinese description of a repeat rule (zero Latin letters)."""
    freq = str(repeat.get("freq") or "none")
    interval = int(repeat.get("interval") or 1)
    if freq == "none":
        return "不重复"
    if freq == "daily":
        return "每天" if interval == 1 else f"每{interval}天"
    if freq == "weekly":
        wds = repeat.get("weekdays") or [WEEKDAYS_ORDER[anchor_dt.weekday()]]
        labels = "、".join(WEEKDAY_ZH[w] for w in wds if w in WEEKDAY_ZH)
        if not labels:
            labels = WEEKDAY_ZH[WEEKDAYS_ORDER[anchor_dt.weekday()]]
        return f"每{labels}" if interval == 1 else f"每{interval}周的{labels}"
    if freq == "monthly":
        return f"每月{anchor_dt.day}日" if interval == 1 else f"每{interval}个月的{anchor_dt.day}日"
    if freq == "yearly":
        return (
            f"每年{anchor_dt.month}月{anchor_dt.day}日"
            if interval == 1
            else f"每{interval}年的{anchor_dt.month}月{anchor_dt.day}日"
        )
    return "不重复"


def _weekly_candidates(anchor_dt: datetime, wd_ints: list[int], interval: int, week_idx: int) -> list[datetime]:
    anchor_mon = anchor_dt.date() - timedelta(days=anchor_dt.weekday())
    out: list[datetime] = []
    for wd in wd_ints:
        d = anchor_mon + timedelta(weeks=week_idx * interval, days=wd)
        out.append(datetime(d.year, d.month, d.day, anchor_dt.hour, anchor_dt.minute, 0, tzinfo=TZ_PLUS8))
    return out


def _monthly_occurrence(anchor_dt: datetime, interval: int, n: int) -> datetime:
    total_m = anchor_dt.year * 12 + (anchor_dt.month - 1) + n * interval
    year, month0 = divmod(total_m, 12)
    month = month0 + 1
    day = min(anchor_dt.day, calendar.monthrange(year, month)[1])
    return datetime(year, month, day, anchor_dt.hour, anchor_dt.minute, 0, tzinfo=TZ_PLUS8)


def _yearly_occurrence(anchor_dt: datetime, interval: int, n: int) -> datetime:
    year = anchor_dt.year + n * interval
    month = anchor_dt.month
    day = min(anchor_dt.day, calendar.monthrange(year, month)[1])
    return datetime(year, month, day, anchor_dt.hour, anchor_dt.minute, 0, tzinfo=TZ_PLUS8)


def _repeat_wd_ints(anchor_dt: datetime, repeat: dict[str, Any]) -> list[int]:
    raw = repeat.get("weekdays") or [WEEKDAYS_ORDER[anchor_dt.weekday()]]
    ints = sorted({WEEKDAY_TO_INT[w] for w in raw if w in WEEKDAY_TO_INT})
    return ints or [anchor_dt.weekday()]


def first_occurrence_at_or_after(anchor_dt: datetime, repeat: dict[str, Any]) -> datetime:
    """Return the first scheduled occurrence on or after anchor_dt."""
    base = anchor_dt.astimezone(TZ_PLUS8).replace(second=0, microsecond=0)
    if repeat.get("freq") != "weekly":
        return base
    wd_ints = set(_repeat_wd_ints(base, repeat))
    for offset in range(0, 7):
        cand_date = base.date() + timedelta(days=offset)
        if cand_date.weekday() in wd_ints:
            return datetime(
                cand_date.year,
                cand_date.month,
                cand_date.day,
                base.hour,
                base.minute,
                0,
                tzinfo=TZ_PLUS8,
            )
    return base


def next_occurrence_after(
    anchor_dt: datetime,
    repeat: dict[str, Any],
    after_dt: datetime,
) -> datetime | None:
    """Compute the earliest scheduled occurrence strictly after after_dt, anchored to anchor_dt."""
    anchor = anchor_dt.astimezone(TZ_PLUS8).replace(second=0, microsecond=0)
    ref = after_dt.astimezone(TZ_PLUS8).replace(second=0, microsecond=0)
    freq = str(repeat.get("freq") or "none")
    interval = max(1, int(repeat.get("interval") or 1))

    if freq == "none":
        return anchor if anchor > ref else None

    if freq == "daily":
        if ref < anchor:
            return anchor
        step_seconds = interval * 86400
        n = int((ref - anchor).total_seconds()) // step_seconds + 1
        return anchor + timedelta(days=n * interval)

    if freq == "weekly":
        wd_ints = _repeat_wd_ints(anchor, repeat)
        anchor_mon = anchor.date() - timedelta(days=anchor.weekday())
        if ref < anchor:
            for cand in _weekly_candidates(anchor, wd_ints, interval, 0):
                if cand >= anchor:
                    return cand
            return _weekly_candidates(anchor, wd_ints, interval, 1)[0]
        ref_mon = ref.date() - timedelta(days=ref.weekday())
        weeks_diff = (ref_mon - anchor_mon).days // 7
        w = max(0, weeks_diff // interval)
        for cand in _weekly_candidates(anchor, wd_ints, interval, w):
            if cand > ref and cand >= anchor:
                return cand
        return _weekly_candidates(anchor, wd_ints, interval, w + 1)[0]

    if freq == "monthly":
        if ref < anchor:
            return _monthly_occurrence(anchor, interval, 0)
        m_diff = (ref.year * 12 + (ref.month - 1)) - (anchor.year * 12 + (anchor.month - 1))
        n = max(0, m_diff // interval)
        while _monthly_occurrence(anchor, interval, n) <= ref:
            n += 1
        return _monthly_occurrence(anchor, interval, n)

    if freq == "yearly":
        if ref < anchor:
            return _yearly_occurrence(anchor, interval, 0)
        n = max(0, (ref.year - anchor.year) // interval)
        while _yearly_occurrence(anchor, interval, n) <= ref:
            n += 1
        return _yearly_occurrence(anchor, interval, n)

    return None


def latest_occurrence_at_or_before(
    anchor_dt: datetime,
    repeat: dict[str, Any],
    target_dt: datetime,
    min_dt: datetime | None = None,
) -> datetime | None:
    """Compute the latest scheduled occurrence <= target_dt (and >= anchor_dt, >= min_dt)."""
    anchor = anchor_dt.astimezone(TZ_PLUS8).replace(second=0, microsecond=0)
    target = target_dt.astimezone(TZ_PLUS8).replace(second=0, microsecond=0)
    lower = anchor
    if min_dt is not None:
        m = min_dt.astimezone(TZ_PLUS8).replace(second=0, microsecond=0)
        if m > lower:
            lower = m
    if target < lower:
        return None

    freq = str(repeat.get("freq") or "none")
    interval = max(1, int(repeat.get("interval") or 1))

    if freq == "none":
        return anchor if lower <= anchor <= target else None

    if freq == "daily":
        step_seconds = interval * 86400
        n = int((target - anchor).total_seconds()) // step_seconds
        cand = anchor + timedelta(days=n * interval)
        return cand if cand >= lower else None

    if freq == "weekly":
        wd_ints = _repeat_wd_ints(anchor, repeat)
        anchor_mon = anchor.date() - timedelta(days=anchor.weekday())
        target_mon = target.date() - timedelta(days=target.weekday())
        weeks_diff = (target_mon - anchor_mon).days // 7
        w = max(0, weeks_diff // interval)
        for check_w in (w, w - 1):
            if check_w < 0:
                continue
            for cand in reversed(_weekly_candidates(anchor, wd_ints, interval, check_w)):
                if lower <= cand <= target:
                    return cand
        return None

    if freq == "monthly":
        m_diff = (target.year * 12 + (target.month - 1)) - (anchor.year * 12 + (anchor.month - 1))
        n = max(0, m_diff // interval) + 1
        while n >= 0:
            cand = _monthly_occurrence(anchor, interval, n)
            if cand <= target:
                return cand if cand >= lower else None
            n -= 1
        return None

    if freq == "yearly":
        n = max(0, (target.year - anchor.year) // interval) + 1
        while n >= 0:
            cand = _yearly_occurrence(anchor, interval, n)
            if cand <= target:
                return cand if cand >= lower else None
            n -= 1
        return None

    return None


def format_reminder_message(text: str, scheduled_at: datetime, now_dt: datetime) -> str:
    """Format the WhatsApp reminder message, adding original time when delivered late."""
    sched_min = scheduled_at.astimezone(TZ_PLUS8).replace(second=0, microsecond=0)
    now_min = now_dt.astimezone(TZ_PLUS8).replace(second=0, microsecond=0)
    if now_min > sched_min:
        return f"⏰ 这条迟了：{text}（原定时间：{sched_min.strftime('%Y-%m-%d %H:%M')}）"
    return f"⏰ 时候到了：{text}"


def _row_repeat_dict(row: dict[str, Any]) -> dict[str, Any]:
    freq = str(row.get("repeat_freq") or "none").strip().lower()
    if freq not in VALID_FREQS:
        raise ValueError(f"invalid repeat_freq: {freq!r}")
    if freq == "none":
        return {"freq": "none"}
    interval = int(row.get("repeat_interval") or 1)
    if interval < 1:
        raise ValueError(f"invalid repeat_interval: {interval!r}")
    if freq == "weekly":
        raw_wds = json.loads(str(row.get("repeat_weekdays") or "[]"))
        if not isinstance(raw_wds, list):
            raise ValueError("repeat_weekdays must be a JSON list")
        wds = sorted({str(w).strip().lower() for w in raw_wds if str(w).strip().lower() in WEEKDAY_TO_INT}, key=lambda w: WEEKDAY_TO_INT[w])
        if not wds:
            anchor_dt = parse_iso_plus8(row.get("anchor_at"))
            if anchor_dt is not None:
                wds = [WEEKDAYS_ORDER[anchor_dt.weekday()]]
        return {"freq": "weekly", "interval": interval, "weekdays": wds}
    return {"freq": freq, "interval": interval}


def spoken_when(when: datetime, now: datetime) -> str:
    """Day and time in plain Chinese, ready to be copied into a reply."""
    days = (when.date() - now.astimezone(when.tzinfo).date()).days
    day = {0: "今天", 1: "明天", 2: "后天"}.get(days)
    if day is None:
        year = f"{when.year}年" if when.year != now.year else ""
        day = f"{year}{when.month}月{when.day}日（{WEEKDAY_ZH[WEEKDAYS_ORDER[when.weekday()]]}）"
    return f"{day} {when:%H:%M}"


def _format_reminder_payload(row: dict[str, Any], now: datetime) -> dict[str, Any]:
    anchor_dt = parse_iso_plus8(row.get("anchor_at"))
    if anchor_dt is None:
        raise ValueError(f"invalid anchor_at: {row.get('anchor_at')!r}")
    repeat = _row_repeat_dict(row)
    next_fire = str(row.get("next_fire_at") or "").strip() or format_iso_plus8(anchor_dt)
    return {
        "text": str(row.get("text") or ""),
        "for_id": str(row.get("for_id") or ""),
        "at": next_fire,
        "next_fire_at": next_fire,
        "when": spoken_when(parse_iso_plus8(next_fire) or anchor_dt, now),
        "repeat": repeat,
        "repeats": repeat["freq"] != "none",
        "repeat_summary": describe_repeat(repeat, anchor_dt),
    }


class ReminderStore:
    """Thread-safe SQLite store for reminders and idempotent delivery tracking."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self._now_fn = now_fn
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
            CREATE TABLE IF NOT EXISTS reminder_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS reminders (
                reminder_id TEXT PRIMARY KEY,
                owner_person_id TEXT NOT NULL,
                owner_name TEXT NOT NULL DEFAULT '',
                chat_id TEXT NOT NULL,
                text TEXT NOT NULL,
                anchor_at TEXT NOT NULL,
                next_fire_at TEXT,
                next_fire_epoch INTEGER,
                repeat_freq TEXT NOT NULL DEFAULT 'none'
                    CHECK(repeat_freq IN ('none', 'daily', 'weekly', 'monthly', 'yearly')),
                repeat_interval INTEGER NOT NULL DEFAULT 1,
                repeat_weekdays TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK(status IN ('active', 'cancelled', 'completed')),
                version INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_reminders_owner_status
                ON reminders(owner_person_id, status);
            CREATE INDEX IF NOT EXISTS idx_reminders_due
                ON reminders(status, next_fire_epoch);

            CREATE TABLE IF NOT EXISTS reminder_deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reminder_id TEXT NOT NULL REFERENCES reminders(reminder_id) ON DELETE CASCADE,
                reminder_version INTEGER NOT NULL,
                scheduled_at TEXT NOT NULL,
                scheduled_epoch INTEGER NOT NULL,
                chat_id TEXT NOT NULL,
                text TEXT NOT NULL,
                status TEXT NOT NULL
                    CHECK(status IN ('claiming', 'sent', 'retry_failed', 'retry_timeout', 'gave_up', 'aborted')),
                attempts INTEGER NOT NULL DEFAULT 0,
                timeout_retries INTEGER NOT NULL DEFAULT 0,
                last_attempt_epoch INTEGER NOT NULL DEFAULT 0,
                outbox_id INTEGER,
                last_error TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(reminder_id, reminder_version, scheduled_epoch)
            );
            CREATE INDEX IF NOT EXISTS idx_reminder_deliveries_status
                ON reminder_deliveries(status, last_attempt_epoch);
            """
        )
        if "for_id" not in {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(reminders)")}:
            # Whom it goes to when that is not the person who asked for it.
            self._conn.execute("ALTER TABLE reminders ADD COLUMN for_id TEXT NOT NULL DEFAULT ''")
        self._conn.commit()

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("提醒数据库已经关闭。")
        return self._conn

    def now(self) -> datetime:
        return now_plus8(self._now_fn)

    def _next_id_locked(self, conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT value FROM reminder_meta WHERE key = 'next_seq'").fetchone()
        next_seq = int(row["value"]) if row is not None else 1
        conn.execute(
            "INSERT OR REPLACE INTO reminder_meta (key, value) VALUES ('next_seq', ?)",
            (str(next_seq + 1),),
        )
        return f"rm_{next_seq}"

    def _abort_pending_deliveries_locked(self, conn: sqlite3.Connection, reminder_id: str, now_ts: float) -> None:
        conn.execute(
            """
            UPDATE reminder_deliveries
            SET status = 'aborted', updated_at = ?
            WHERE reminder_id = ? AND status IN ('claiming', 'retry_failed', 'retry_timeout')
            """,
            (now_ts, reminder_id),
        )

    def create_reminder(
        self,
        *,
        owner_person_id: str,
        owner_name: str,
        chat_id: str,
        text: str,
        anchor_at: datetime,
        next_fire_at: datetime,
        repeat: dict[str, Any],
        for_id: str = "",
    ) -> dict[str, Any]:
        now_ts = time.time()
        anchor_iso = format_iso_plus8(anchor_at)
        next_iso = format_iso_plus8(next_fire_at)
        next_epoch = int(parse_iso_plus8(next_iso).timestamp())  # type: ignore[union-attr]
        freq = str(repeat.get("freq") or "none")
        interval = int(repeat.get("interval") or 1) if freq != "none" else 1
        weekdays_json = json.dumps(repeat.get("weekdays") or [], ensure_ascii=False)
        with self._lock:
            conn = self._conn_or_raise()
            rid = self._next_id_locked(conn)
            conn.execute(
                """
                INSERT INTO reminders (
                    reminder_id, owner_person_id, owner_name, chat_id, text,
                    anchor_at, next_fire_at, next_fire_epoch,
                    repeat_freq, repeat_interval, repeat_weekdays,
                    status, version, created_at, updated_at, for_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?)
                """,
                (
                    rid,
                    owner_person_id,
                    owner_name,
                    chat_id,
                    text,
                    anchor_iso,
                    next_iso,
                    next_epoch,
                    freq,
                    interval,
                    weekdays_json,
                    now_ts,
                    now_ts,
                    for_id,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM reminders WHERE reminder_id = ?", (rid,)).fetchone()
            return dict(row)

    def get_reminder(self, reminder_id: str, owner_person_id: str | None = None) -> dict[str, Any] | None:
        rid = str(reminder_id or "").strip()
        if not rid:
            return None
        with self._lock:
            conn = self._conn_or_raise()
            if owner_person_id is not None:
                row = conn.execute(
                    "SELECT * FROM reminders WHERE reminder_id = ? AND owner_person_id = ?",
                    (rid, owner_person_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM reminders WHERE reminder_id = ?",
                    (rid,),
                ).fetchone()
            return dict(row) if row is not None else None

    def list_reminders(self, owner_person_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                """
                SELECT * FROM reminders
                WHERE owner_person_id = ? AND status IN ('active', 'cancelled')
                ORDER BY
                    CASE WHEN next_fire_epoch IS NULL THEN 1 ELSE 0 END ASC,
                    next_fire_epoch ASC,
                    reminder_id ASC
                """,
                (owner_person_id,),
            ).fetchall()
        active: list[dict[str, Any]] = []
        cancelled: list[dict[str, Any]] = []
        for raw in rows:
            item = dict(raw)
            if item["status"] == "active":
                active.append(item)
            elif item["status"] == "cancelled":
                cancelled.append(item)
        return active, cancelled

    def list_all_rows(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute("SELECT * FROM reminders ORDER BY created_at ASC, reminder_id ASC").fetchall()
            return [dict(r) for r in rows]

    def update_reminder(
        self,
        *,
        reminder_id: str,
        owner_person_id: str,
        text: str,
        anchor_at: datetime,
        next_fire_at: datetime,
        repeat: dict[str, Any],
    ) -> dict[str, Any] | None:
        now_ts = time.time()
        anchor_iso = format_iso_plus8(anchor_at)
        next_iso = format_iso_plus8(next_fire_at)
        next_epoch = int(parse_iso_plus8(next_iso).timestamp())  # type: ignore[union-attr]
        freq = str(repeat.get("freq") or "none")
        interval = int(repeat.get("interval") or 1) if freq != "none" else 1
        weekdays_json = json.dumps(repeat.get("weekdays") or [], ensure_ascii=False)
        with self._lock:
            conn = self._conn_or_raise()
            cur = conn.execute(
                """
                UPDATE reminders
                SET text = ?,
                    anchor_at = ?,
                    next_fire_at = ?,
                    next_fire_epoch = ?,
                    repeat_freq = ?,
                    repeat_interval = ?,
                    repeat_weekdays = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE reminder_id = ? AND owner_person_id = ? AND status = 'active'
                """,
                (
                    text,
                    anchor_iso,
                    next_iso,
                    next_epoch,
                    freq,
                    interval,
                    weekdays_json,
                    now_ts,
                    reminder_id,
                    owner_person_id,
                ),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return None
            self._abort_pending_deliveries_locked(conn, reminder_id, now_ts)
            conn.commit()
            row = conn.execute("SELECT * FROM reminders WHERE reminder_id = ?", (reminder_id,)).fetchone()
            return dict(row) if row is not None else None

    def cancel_reminder(self, *, reminder_id: str, owner_person_id: str) -> dict[str, Any] | None:
        now_ts = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            cur = conn.execute(
                """
                UPDATE reminders
                SET status = 'cancelled',
                    version = version + 1,
                    updated_at = ?
                WHERE reminder_id = ? AND owner_person_id = ? AND status = 'active'
                """,
                (now_ts, reminder_id, owner_person_id),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return None
            self._abort_pending_deliveries_locked(conn, reminder_id, now_ts)
            conn.commit()
            row = conn.execute("SELECT * FROM reminders WHERE reminder_id = ?", (reminder_id,)).fetchone()
            return dict(row) if row is not None else None

    def restore_reminder(
        self,
        *,
        reminder_id: str,
        owner_person_id: str,
        next_fire_at: datetime,
    ) -> dict[str, Any] | None:
        now_ts = time.time()
        next_iso = format_iso_plus8(next_fire_at)
        next_epoch = int(parse_iso_plus8(next_iso).timestamp())  # type: ignore[union-attr]
        with self._lock:
            conn = self._conn_or_raise()
            cur = conn.execute(
                """
                UPDATE reminders
                SET status = 'active',
                    next_fire_at = ?,
                    next_fire_epoch = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE reminder_id = ? AND owner_person_id = ? AND status = 'cancelled'
                """,
                (next_iso, next_epoch, now_ts, reminder_id, owner_person_id),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return None
            conn.commit()
            row = conn.execute("SELECT * FROM reminders WHERE reminder_id = ?", (reminder_id,)).fetchone()
            return dict(row) if row is not None else None

    def recover_on_startup(self) -> int:
        """Turn stale claiming rows into retry_failed so a crash never loses a reminder."""
        now_ts = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            cur = conn.execute(
                """
                UPDATE reminder_deliveries
                SET status = 'retry_failed',
                    last_attempt_epoch = 0,
                    last_error = CASE WHEN last_error != '' THEN last_error ELSE 'restarted while sending' END,
                    updated_at = ?
                WHERE status = 'claiming'
                """,
                (now_ts,),
            )
            conn.commit()
            return int(cur.rowcount)

    def claim_due_deliveries(self, now_dt: datetime | None = None) -> list[dict[str, Any]]:
        """Atomically claim due occurrences and due retries before sending."""
        current = (now_dt if now_dt is not None else self.now()).astimezone(TZ_PLUS8).replace(second=0, microsecond=0)
        now_min_epoch = int(current.timestamp())
        now_ts = time.time()
        claimed: list[dict[str, Any]] = []

        with self._lock:
            conn = self._conn_or_raise()
            due_rows = conn.execute(
                """
                SELECT * FROM reminders
                WHERE status = 'active' AND next_fire_epoch IS NOT NULL AND next_fire_epoch <= ?
                ORDER BY next_fire_epoch ASC, reminder_id ASC
                """,
                (now_min_epoch,),
            ).fetchall()

            for raw_row in due_rows:
                row = dict(raw_row)
                rid = str(row.get("reminder_id") or "")
                sp_name = "sp_claim_due"
                conn.execute(f"SAVEPOINT {sp_name}")
                try:
                    chat_id = str(row.get("chat_id") or "").strip()
                    text = str(row.get("text") or "").strip()
                    if not chat_id or not text:
                        raise ValueError(f"missing chat_id or text on reminder {rid}")
                    if row["for_id"]:
                        text = f"{text}（{row['owner_name']}让我提醒的）"
                    anchor_dt = parse_iso_plus8(row.get("anchor_at"))
                    next_fire_dt = parse_iso_plus8(row.get("next_fire_at"))
                    if anchor_dt is None or next_fire_dt is None:
                        raise ValueError(f"invalid timestamps on reminder {rid}")
                    repeat = _row_repeat_dict(row)
                    version = int(row.get("version") or 1)

                    if repeat["freq"] == "none":
                        due_dt = next_fire_dt
                        due_epoch = int(due_dt.timestamp())
                        existing = conn.execute(
                            """
                            SELECT id FROM reminder_deliveries
                            WHERE reminder_id = ? AND reminder_version = ? AND scheduled_epoch = ?
                            """,
                            (rid, version, due_epoch),
                        ).fetchone()
                        if existing is None:
                            cur = conn.execute(
                                """
                                INSERT INTO reminder_deliveries (
                                    reminder_id, reminder_version, scheduled_at, scheduled_epoch,
                                    chat_id, text, status, attempts, timeout_retries,
                                    last_attempt_epoch, outbox_id, last_error, created_at, updated_at
                                )
                                VALUES (?, ?, ?, ?, ?, ?, 'claiming', 1, 0, ?, NULL, '', ?, ?)
                                """,
                                (
                                    rid,
                                    version,
                                    format_iso_plus8(due_dt),
                                    due_epoch,
                                    chat_id,
                                    text,
                                    now_min_epoch,
                                    now_ts,
                                    now_ts,
                                ),
                            )
                            drow = conn.execute(
                                "SELECT * FROM reminder_deliveries WHERE id = ?",
                                (int(cur.lastrowid),),
                            ).fetchone()
                            if drow is not None:
                                claimed.append(dict(drow))
                    else:
                        due_dt = latest_occurrence_at_or_before(
                            anchor_dt, repeat, current, min_dt=next_fire_dt
                        )
                        if due_dt is None:
                            due_dt = next_fire_dt
                        due_epoch = int(due_dt.timestamp())
                        following_dt = next_occurrence_after(anchor_dt, repeat, due_dt)
                        if following_dt is None:
                            raise ValueError(f"cannot compute next occurrence for repeating reminder {rid}")

                        conn.execute(
                            """
                            UPDATE reminder_deliveries
                            SET status = 'aborted', updated_at = ?
                            WHERE reminder_id = ?
                              AND scheduled_epoch < ?
                              AND status IN ('retry_failed', 'retry_timeout')
                            """,
                            (now_ts, rid, due_epoch),
                        )
                        conn.execute(
                            """
                            UPDATE reminders
                            SET next_fire_at = ?, next_fire_epoch = ?, updated_at = ?
                            WHERE reminder_id = ?
                            """,
                            (
                                format_iso_plus8(following_dt),
                                int(following_dt.timestamp()),
                                now_ts,
                                rid,
                            ),
                        )
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO reminder_deliveries (
                                reminder_id, reminder_version, scheduled_at, scheduled_epoch,
                                chat_id, text, status, attempts, timeout_retries,
                                last_attempt_epoch, outbox_id, last_error, created_at, updated_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, 'claiming', 1, 0, ?, NULL, '', ?, ?)
                            """,
                            (
                                rid,
                                version,
                                format_iso_plus8(due_dt),
                                due_epoch,
                                chat_id,
                                text,
                                now_min_epoch,
                                now_ts,
                                now_ts,
                            ),
                        )
                        if cur.rowcount == 1:
                            drow = conn.execute(
                                "SELECT * FROM reminder_deliveries WHERE id = ?",
                                (int(cur.lastrowid),),
                            ).fetchone()
                            if drow is not None:
                                claimed.append(dict(drow))
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                except Exception:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                    logger.exception("Skipped corrupt due reminder %s", rid)

            retry_rows = conn.execute(
                """
                SELECT * FROM reminder_deliveries
                WHERE status IN ('retry_failed', 'retry_timeout')
                  AND last_attempt_epoch < ?
                ORDER BY scheduled_epoch ASC, id ASC
                """,
                (now_min_epoch,),
            ).fetchall()

            for raw_delivery in retry_rows:
                d = dict(raw_delivery)
                did = int(d["id"])
                rid = str(d["reminder_id"])
                dver = int(d["reminder_version"])
                sp_name = "sp_claim_retry"
                conn.execute(f"SAVEPOINT {sp_name}")
                try:
                    parent = conn.execute(
                        "SELECT status, version FROM reminders WHERE reminder_id = ?",
                        (rid,),
                    ).fetchone()
                    if (
                        parent is None
                        or str(parent["status"]) == "cancelled"
                        or int(parent["version"]) != dver
                    ):
                        conn.execute(
                            "UPDATE reminder_deliveries SET status = 'aborted', updated_at = ? WHERE id = ?",
                            (now_ts, did),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE reminder_deliveries
                            SET status = 'claiming',
                                attempts = attempts + 1,
                                last_attempt_epoch = ?,
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (now_min_epoch, now_ts, did),
                        )
                        updated = conn.execute(
                            "SELECT * FROM reminder_deliveries WHERE id = ?",
                            (did,),
                        ).fetchone()
                        if updated is not None:
                            claimed.append(dict(updated))
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                except Exception:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                    logger.exception("Skipped corrupt retry delivery %s", did)

            conn.commit()
        return claimed

    def is_delivery_still_valid(self, delivery_id: int, reminder_id: str, reminder_version: int) -> bool:
        """Re-check immediately before sending so same-minute cancel/update prevents delivery."""
        now_ts = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            drow = conn.execute(
                "SELECT status FROM reminder_deliveries WHERE id = ?",
                (int(delivery_id),),
            ).fetchone()
            if drow is None or str(drow["status"]) != "claiming":
                return False
            parent = conn.execute(
                "SELECT status, version FROM reminders WHERE reminder_id = ?",
                (str(reminder_id),),
            ).fetchone()
            if (
                parent is None
                or str(parent["status"]) == "cancelled"
                or int(parent["version"]) != int(reminder_version)
            ):
                conn.execute(
                    "UPDATE reminder_deliveries SET status = 'aborted', updated_at = ? WHERE id = ?",
                    (now_ts, int(delivery_id)),
                )
                conn.commit()
                return False
            return True

    def mark_delivery_sent(self, delivery_id: int, outbox_id: int | None = None) -> None:
        now_ts = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            drow = conn.execute(
                "SELECT reminder_id, reminder_version FROM reminder_deliveries WHERE id = ?",
                (int(delivery_id),),
            ).fetchone()
            conn.execute(
                """
                UPDATE reminder_deliveries
                SET status = 'sent', outbox_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (outbox_id, now_ts, int(delivery_id)),
            )
            if drow is not None:
                conn.execute(
                    """
                    UPDATE reminders
                    SET status = 'completed', next_fire_at = NULL, next_fire_epoch = NULL, updated_at = ?
                    WHERE reminder_id = ?
                      AND version = ?
                      AND status = 'active'
                      AND repeat_freq = 'none'
                    """,
                    (now_ts, str(drow["reminder_id"]), int(drow["reminder_version"])),
                )
            conn.commit()

    def mark_delivery_outcome(
        self,
        delivery_id: int,
        *,
        is_timeout: bool,
        outbox_id: int | None = None,
        error_detail: str = "",
    ) -> str:
        """Record a failed or timed-out send attempt; timeout retries at most once."""
        now_ts = time.time()
        err = str(error_detail or "")
        with self._lock:
            conn = self._conn_or_raise()
            drow = conn.execute(
                """
                SELECT reminder_id, reminder_version, timeout_retries
                FROM reminder_deliveries WHERE id = ?
                """,
                (int(delivery_id),),
            ).fetchone()
            if drow is None:
                return "aborted"
            timeout_retries = int(drow["timeout_retries"] or 0)
            if timeout_retries >= 1:
                new_status = "gave_up"
                conn.execute(
                    """
                    UPDATE reminder_deliveries
                    SET status = 'gave_up', outbox_id = ?, last_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (outbox_id, err, now_ts, int(delivery_id)),
                )
                conn.execute(
                    """
                    UPDATE reminders
                    SET status = 'completed', next_fire_at = NULL, next_fire_epoch = NULL, updated_at = ?
                    WHERE reminder_id = ?
                      AND version = ?
                      AND status = 'active'
                      AND repeat_freq = 'none'
                    """,
                    (now_ts, str(drow["reminder_id"]), int(drow["reminder_version"])),
                )
            elif is_timeout:
                new_status = "retry_timeout"
                conn.execute(
                    """
                    UPDATE reminder_deliveries
                    SET status = 'retry_timeout',
                        timeout_retries = 1,
                        outbox_id = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (outbox_id, err, now_ts, int(delivery_id)),
                )
            else:
                new_status = "retry_failed"
                conn.execute(
                    """
                    UPDATE reminder_deliveries
                    SET status = 'retry_failed',
                        outbox_id = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (outbox_id, err, now_ts, int(delivery_id)),
                )
            conn.commit()
            return new_status

    def list_deliveries(self, reminder_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_raise()
            if reminder_id is not None:
                rows = conn.execute(
                    "SELECT * FROM reminder_deliveries WHERE reminder_id = ? ORDER BY id ASC",
                    (reminder_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM reminder_deliveries ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> ReminderStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class ReminderHandler:
    """LiveBackend handler and read-back checker for `reminder_manage`."""

    def __init__(self, backend: LiveBackend, store: ReminderStore) -> None:
        self.backend = backend
        self.store = store

    def _resolve_owner(self) -> tuple[str | None, str]:
        if self.backend.person_registry is not None:
            person = self.backend.person_registry.find_person(self.backend.caller)
            if person is None:
                return None, ""
            return str(person.person_id), str(person.canonical_name)
        caller = str(self.backend.caller or "").strip()
        if not caller:
            return None, ""
        return caller, caller

    def _chat_for(self, for_id: str) -> str:
        return self.backend.relay.chat_of(for_id) if for_id else str(self.backend.chat_id or "").strip()

    def handle(self, args: dict[str, Any]) -> dict[str, Any]:
        owner_id, owner_name = self._resolve_owner()
        if owner_id is None:
            return {"ok": False, "status": "failed", "error": "暂时无法确认您的身份，没法操作提醒。"}

        action = str(args.get("action") or "").strip()
        now_dt = self.store.now().replace(second=0, microsecond=0)

        if action == "list":
            active_rows, cancelled_rows = self.store.list_reminders(owner_id)
            reminders_out: list[dict[str, Any]] = []
            for row in active_rows:
                try:
                    reminders_out.append({"reminder_id": row["reminder_id"], **_format_reminder_payload(row, self.store.now())})
                except Exception:
                    logger.exception("Skipped corrupt active reminder %s during list", row.get("reminder_id"))
            cancelled_out: list[dict[str, Any]] = []
            for row in cancelled_rows:
                try:
                    cancelled_out.append({"reminder_id": row["reminder_id"], **_format_reminder_payload(row, self.store.now())})
                except Exception:
                    logger.exception("Skipped corrupt cancelled reminder %s during list", row.get("reminder_id"))
            res: dict[str, Any] = {"ok": True, "reminders": reminders_out}
            if cancelled_out:
                res["cancelled"] = cancelled_out
            return res

        if action == "create":
            for_id = str(args.get("for_id") or "")
            chat_id = self._chat_for(for_id)
            if not chat_id and for_id:
                return {"ok": False, "status": "failed", "error": "还没有登记这个人的手机号码，没有存。"}
            if not chat_id:
                return {"ok": False, "status": "failed", "error": "当前对话没有发送地址，没法保存提醒。"}
            text = str(args.get("text") or "").strip()
            if not text:
                return {"ok": False, "status": "failed", "error": "请说明要提醒什么内容。"}
            at_dt = parse_iso_plus8(args.get("at"))
            if at_dt is None:
                return {"ok": False, "status": "failed", "error": "提醒时间格式不对，请说明具体日期和时间。"}
            if at_dt <= now_dt:
                return {"ok": False, "status": "failed", "error": "这个时间已经过去了，请重新说一个将来的时间。"}
            repeat, rep_err = normalize_repeat(args.get("repeat"), anchor_dt=at_dt)
            if rep_err is not None or repeat is None:
                return {"ok": False, "status": "failed", "error": rep_err or "重复规则不对，请重新说明。"}
            first_dt = first_occurrence_at_or_after(at_dt, repeat)
            if first_dt <= now_dt:
                return {"ok": False, "status": "failed", "error": "这个时间已经过去了，请重新说一个将来的时间。"}
            row = self.store.create_reminder(
                owner_person_id=owner_id,
                owner_name=owner_name,
                chat_id=chat_id,
                text=text,
                anchor_at=first_dt,
                next_fire_at=first_dt,
                repeat=repeat,
                for_id=for_id,
            )
            payload = _format_reminder_payload(row, self.store.now())
            return {
                "ok": True,
                "action": "create",
                "reminder_id": row["reminder_id"],
                "next_fire_at": payload["next_fire_at"],
                "repeats": payload["repeats"],
                "reminder": payload,
            }

        rid = str(args.get("reminder_id") or "").strip()
        if not rid:
            return {"ok": False, "status": "failed", "error": "请先说明要操作哪条提醒。"}

        existing = self.store.get_reminder(rid, owner_person_id=owner_id)
        if existing is None:
            return {"ok": False, "status": "failed", "error": "没有找到这条提醒。"}

        if action == "cancel":
            if existing["status"] == "cancelled":
                return {"ok": False, "status": "failed", "error": "这条提醒已经取消过了。"}
            if existing["status"] != "active":
                return {"ok": False, "status": "failed", "error": "这条提醒已经发送过了，不用再取消。"}
            updated = self.store.cancel_reminder(reminder_id=rid, owner_person_id=owner_id)
            if updated is None:
                return {"ok": False, "status": "failed", "error": "取消提醒失败，请稍后再试。"}
            payload = _format_reminder_payload(updated, self.store.now())
            return {
                "ok": True,
                "action": "cancel",
                "reminder_id": rid,
                "reminder": payload,
            }

        if action == "restore":
            if existing["status"] != "cancelled":
                return {"ok": False, "status": "failed", "error": "这条提醒没有被取消，不需要恢复。"}
            try:
                anchor_dt = parse_iso_plus8(existing["anchor_at"])
                existing_next = parse_iso_plus8(existing.get("next_fire_at")) or anchor_dt
                repeat = _row_repeat_dict(existing)
            except Exception:
                logger.exception("Corrupt reminder %s cannot be restored", rid)
                return {"ok": False, "status": "failed", "error": "这条提醒记录有点问题，没法恢复。"}
            if anchor_dt is None or existing_next is None:
                return {"ok": False, "status": "failed", "error": "这条提醒记录有点问题，没法恢复。"}

            if repeat["freq"] == "none":
                if existing_next <= now_dt:
                    return {
                        "ok": False,
                        "status": "failed",
                        "error": "这条单次提醒的时间已经过去了，无法恢复，请重新设置一个新的提醒。",
                    }
                next_dt = existing_next
            else:
                if existing_next > now_dt:
                    next_dt = existing_next
                else:
                    nxt = next_occurrence_after(anchor_dt, repeat, now_dt)
                    if nxt is None:
                        return {"ok": False, "status": "failed", "error": "没能算出下次提醒时间，请重新设置。"}
                    next_dt = nxt

            updated = self.store.restore_reminder(
                reminder_id=rid,
                owner_person_id=owner_id,
                next_fire_at=next_dt,
            )
            if updated is None:
                return {"ok": False, "status": "failed", "error": "恢复提醒失败，请稍后再试。"}
            payload = _format_reminder_payload(updated, self.store.now())
            return {
                "ok": True,
                "action": "restore",
                "reminder_id": rid,
                "next_fire_at": payload["next_fire_at"],
                "repeats": payload["repeats"],
                "reminder": payload,
            }

        if action == "update":
            if existing["status"] != "active":
                return {"ok": False, "status": "failed", "error": "只能修改还没取消、还没结束的提醒。"}
            has_change = any(k in args for k in ("text", "at", "repeat"))
            if not has_change:
                return {"ok": False, "status": "failed", "error": "请说明要把这条提醒改成什么。"}

            try:
                old_anchor = parse_iso_plus8(existing["anchor_at"])
                old_next = parse_iso_plus8(existing.get("next_fire_at")) or old_anchor
                old_repeat = _row_repeat_dict(existing)
            except Exception:
                logger.exception("Corrupt reminder %s cannot be updated", rid)
                return {"ok": False, "status": "failed", "error": "这条提醒记录有点问题，没法修改。"}
            if old_anchor is None or old_next is None:
                return {"ok": False, "status": "failed", "error": "这条提醒记录有点问题，没法修改。"}

            new_text = str(args["text"]).strip() if "text" in args else str(existing["text"])
            if not new_text:
                return {"ok": False, "status": "failed", "error": "提醒内容不能为空。"}

            if "at" in args:
                new_at = parse_iso_plus8(args["at"])
                if new_at is None:
                    return {"ok": False, "status": "failed", "error": "提醒时间格式不对，请说明具体日期和时间。"}
                if new_at <= now_dt:
                    return {"ok": False, "status": "failed", "error": "这个时间已经过去了，请重新说一个将来的时间。"}
                new_anchor = new_at
            else:
                new_anchor = old_anchor

            if "repeat" in args:
                new_repeat, rep_err = normalize_repeat(args["repeat"], anchor_dt=new_anchor)
                if rep_err is not None or new_repeat is None:
                    return {"ok": False, "status": "failed", "error": rep_err or "重复规则不对，请重新说明。"}
            else:
                new_repeat = old_repeat

            if "at" in args:
                new_next = first_occurrence_at_or_after(new_anchor, new_repeat)
                new_anchor = new_next
            elif "repeat" in args:
                if new_repeat["freq"] == "none":
                    new_next = old_next if old_next > now_dt else new_anchor
                else:
                    if old_next > now_dt and first_occurrence_at_or_after(old_next, new_repeat) == old_next:
                        new_next = old_next
                    else:
                        nxt = next_occurrence_after(new_anchor, new_repeat, now_dt)
                        if nxt is None:
                            return {"ok": False, "status": "failed", "error": "没能算出下次提醒时间，请重新说明。"}
                        new_next = nxt
            else:
                new_next = old_next

            if new_next <= now_dt:
                return {"ok": False, "status": "failed", "error": "这个时间已经过去了，请重新说一个将来的时间。"}

            updated = self.store.update_reminder(
                reminder_id=rid,
                owner_person_id=owner_id,
                text=new_text,
                anchor_at=new_anchor,
                next_fire_at=new_next,
                repeat=new_repeat,
            )
            if updated is None:
                return {"ok": False, "status": "failed", "error": "修改提醒失败，请稍后再试。"}
            payload = _format_reminder_payload(updated, self.store.now())
            return {
                "ok": True,
                "action": "update",
                "reminder_id": rid,
                "next_fire_at": payload["next_fire_at"],
                "repeats": payload["repeats"],
                "reminder": payload,
            }

        return {"ok": False, "status": "failed", "error": "不支持这个提醒操作。"}

    def readback(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        """Re-read the row from SQLite and verify the change actually persisted."""
        owner_id, _ = self._resolve_owner()
        if owner_id is None:
            return False
        rid = str(result.get("reminder_id") or args.get("reminder_id") or "").strip()
        if not rid:
            return False
        row = self.store.get_reminder(rid, owner_person_id=owner_id)
        if row is None:
            return False
        action = str(args.get("action") or "").strip()
        if action == "cancel":
            return row["status"] == "cancelled" and row["owner_person_id"] == owner_id
        if action in ("create", "update", "restore"):
            payload = result.get("reminder")
            if not isinstance(payload, dict):
                return False
            if row["status"] != "active" or row["owner_person_id"] != owner_id:
                return False
            if action == "create" and row["chat_id"] != self._chat_for(str(args.get("for_id") or "")):
                return False
            if row["text"] != payload.get("text"):
                return False
            if row["next_fire_at"] != payload.get("at"):
                return False
            try:
                stored_repeat = _row_repeat_dict(row)
            except Exception:
                return False
            return stored_repeat == payload.get("repeat")
        return False


def register_reminder_tool(backend: LiveBackend, store: ReminderStore) -> ReminderHandler:
    """Register the real `reminder_manage` handler and read-back on a LiveBackend."""
    handler = ReminderHandler(backend, store)
    backend.register(
        "reminder_manage",
        handler.handle,
        read_actions=("list",),
        readback=handler.readback,
    )
    return handler


class ReminderScheduler:
    """Background thread checking due reminders at the start of every minute."""

    def __init__(
        self,
        *,
        reminder_store: ReminderStore,
        waha_client: Any,
        message_store: MessageStore | None = None,
        now_fn: Callable[[], datetime] | None = None,
        every_minute: Callable[[], None] | None = None,
    ) -> None:
        self.every_minute = every_minute
        self.reminder_store = reminder_store
        self.waha_client = waha_client
        self.message_store = message_store
        self._now_fn = now_fn
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()

    def _now(self) -> datetime:
        if self._now_fn is not None:
            return now_plus8(self._now_fn)
        return self.reminder_store.now()

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            try:
                self.reminder_store.recover_on_startup()
            except Exception:
                logger.exception("Failed to recover stale reminder deliveries on startup")
            self._thread = threading.Thread(
                target=self._loop,
                name="butler-reminder-scheduler",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        with self._state_lock:
            self._stop_event.set()
            th = self._thread
        if th is not None and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=timeout)
        with self._state_lock:
            if self._thread is th and (th is None or not th.is_alive()):
                self._thread = None

    def tick(self) -> int:
        """Check and send all currently due and retryable reminders once."""
        now_dt = self._now().astimezone(TZ_PLUS8).replace(second=0, microsecond=0)
        try:
            deliveries = self.reminder_store.claim_due_deliveries(now_dt)
        except Exception:
            logger.exception("Failed to claim due reminders")
            return 0

        sent_count = 0
        for delivery in deliveries:
            did = int(delivery["id"])
            rid = str(delivery["reminder_id"])
            dver = int(delivery["reminder_version"])
            chat_id = str(delivery["chat_id"])
            text = str(delivery["text"])
            outbox_id: int | None = None
            try:
                if not self.reminder_store.is_delivery_still_valid(did, rid, dver):
                    continue
                sched_dt = parse_iso_plus8(delivery["scheduled_at"])
                if sched_dt is None:
                    raise ValueError(f"invalid scheduled_at on delivery {did}")
                msg_text = format_reminder_message(text, sched_dt, now_dt)

                if self.message_store is not None:
                    outbox_id = self.message_store.begin_outbox(chat_id, msg_text, inbox_seq=None)

                try:
                    resp = self.waha_client.send_text(chat_id, msg_text)
                except Exception as exc:
                    is_timeout = _is_timeout_exc(exc)
                    out_status = "unconfirmed" if is_timeout else "failed"
                    logger.warning(
                        "Reminder delivery %s (%s) %s for %s: %s",
                        did,
                        rid,
                        out_status,
                        chat_id,
                        exc,
                    )
                    if self.message_store is not None and outbox_id is not None:
                        try:
                            self.message_store.finish_outbox(outbox_id, out_status, error_detail=str(exc))
                        except Exception:
                            logger.exception("Failed to update outbox %s to %s", outbox_id, out_status)
                    self.reminder_store.mark_delivery_outcome(
                        did,
                        is_timeout=is_timeout,
                        outbox_id=outbox_id,
                        error_detail=str(exc),
                    )
                    continue

                wa_msg_id = _extract_wa_msg_id(resp)
                if self.message_store is not None and outbox_id is not None:
                    try:
                        self.message_store.finish_outbox(outbox_id, "sent", wa_msg_id=wa_msg_id)
                    except Exception:
                        logger.exception("Failed to update outbox %s to sent", outbox_id)
                self.reminder_store.mark_delivery_sent(did, outbox_id=outbox_id)
                sent_count += 1
            except Exception as exc:
                logger.exception("Unhandled error while sending reminder delivery %s (%s)", did, rid)
                if self.message_store is not None and outbox_id is not None:
                    try:
                        self.message_store.finish_outbox(outbox_id, "failed", error_detail=str(exc))
                    except Exception:
                        logger.exception("Failed to mark outbox %s as failed", outbox_id)
                try:
                    self.reminder_store.mark_delivery_outcome(
                        did,
                        is_timeout=False,
                        outbox_id=outbox_id,
                        error_detail=str(exc),
                    )
                except Exception:
                    logger.exception("Failed to record outcome for reminder delivery %s", did)
        return sent_count

    def _loop(self) -> None:
        # Check immediately on startup.
        try:
            self.tick()
        except Exception:
            logger.exception("Initial reminder tick failed")

        now = self._now()
        next_target = now.replace(second=0, microsecond=0) + timedelta(minutes=1)

        while not self._stop_event.is_set():
            now = self._now()
            if now >= next_target:
                try:
                    self.tick()
                except Exception:
                    logger.exception("Scheduled reminder tick failed")
                try:
                    if self.every_minute is not None:
                        self.every_minute()
                except Exception:
                    logger.exception("Tidying up the schedules failed")
                after = self._now()
                next_target = max(
                    next_target + timedelta(minutes=1),
                    after.replace(second=0, microsecond=0) + timedelta(minutes=1),
                )
            else:
                remaining = (next_target - now).total_seconds()
                self._stop_event.wait(timeout=max(0.01, min(remaining, 1.0)))
