"""Real SQLite-backed verbatim customer feedback (`feedback_save`)."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .backend import LiveBackend
from .reminders import TZ_PLUS8, now_plus8, spoken_when

logger = logging.getLogger(__name__)


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ_PLUS8)
    return dt.astimezone(TZ_PLUS8)


class FeedbackStore:
    """Thread-safe and multi-connection-safe SQLite store for verbatim feedback."""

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
        assert self._conn is not None
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS feedback_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                speaker_person_id TEXT NOT NULL,
                speaker_name TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                chat_type TEXT NOT NULL DEFAULT 'dm',
                message TEXT NOT NULL,
                created_at_iso TEXT NOT NULL,
                created_at_epoch REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_feedback_created
                ON feedback_entries(created_at_epoch DESC, id DESC);
            """
        )

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("反馈数据库已经关闭。")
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

    def save_feedback(
        self,
        *,
        speaker_person_id: str,
        speaker_name: str,
        chat_id: str,
        chat_type: str,
        message: str,
    ) -> dict[str, Any]:
        """Store the speaker's message verbatim with speaker, chat, and timestamp."""
        now_dt = self.now()
        now_iso = now_dt.isoformat(timespec="seconds")
        now_epoch = now_dt.timestamp()
        with self._lock:
            with self._write_tx() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO feedback_entries (
                        speaker_person_id, speaker_name, chat_id, chat_type,
                        message, created_at_iso, created_at_epoch
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        speaker_person_id,
                        speaker_name,
                        chat_id,
                        chat_type,
                        message,
                        now_iso,
                        now_epoch,
                    ),
                )
                fid = int(cur.lastrowid)
                row = conn.execute("SELECT * FROM feedback_entries WHERE id = ?", (fid,)).fetchone()
                return dict(row)

    def get_feedback(self, feedback_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                "SELECT * FROM feedback_entries WHERE id = ?",
                (int(feedback_id),),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_feedback(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                "SELECT * FROM feedback_entries ORDER BY created_at_epoch DESC, id DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def count_feedback(self) -> int:
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute("SELECT COUNT(*) AS n FROM feedback_entries").fetchone()
            return int(row["n"]) if row is not None else 0

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> FeedbackStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class FeedbackHandler:
    """LiveBackend handler and read-back checker for `feedback_save`."""

    def __init__(self, backend: LiveBackend, store: FeedbackStore) -> None:
        self.backend = backend
        self.store = store

    def _resolve_speaker(self) -> tuple[str | None, str]:
        if self.backend.person_registry is not None:
            person = self.backend.person_registry.find_person(self.backend.caller)
            if person is None:
                return None, ""
            return str(person.person_id), str(person.canonical_name)
        caller = str(self.backend.caller or "").strip()
        if not caller:
            return None, ""
        return caller, caller

    def handle(self, args: dict[str, Any]) -> dict[str, Any]:
        if args:
            return {"ok": False, "status": "failed", "error": "记录反馈不需要额外参数。"}
        speaker_id, speaker_name = self._resolve_speaker()
        if speaker_id is None:
            return {"ok": False, "status": "no_permission", "error": "这件事不在您的权限里，我不能办。"}
        raw_msg = str(self.backend.current_goal or "")
        if not raw_msg.strip():
            return {"ok": False, "status": "failed", "error": "当前消息是空的，没有可以记录的反馈。"}
        chat_id = str(self.backend.chat_id or "")
        chat_type = str(self.backend.chat_type or "dm")
        row = self.store.save_feedback(
            speaker_person_id=speaker_id,
            speaker_name=speaker_name,
            chat_id=chat_id,
            chat_type=chat_type,
            message=raw_msg,
        )
        created_dt = _parse_iso_dt(row.get("created_at_iso")) or self.store.now()
        total = self.store.count_feedback()
        return {
            "ok": True,
            "feedback_id": int(row["id"]),
            "saved_verbatim": str(row["message"]),
            "who": str(row["speaker_name"]),
            "when": spoken_when(created_dt, self.store.now()),
            "total": total,
            "workflow_complete": True,
            "message": "已原样记录反馈，无需再调用任何工具；请简短告知用户已记下，主人之后会看（不要说问题已经修好）。",
        }

    def readback(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        speaker_id, _ = self._resolve_speaker()
        if speaker_id is None:
            return False
        fid = result.get("feedback_id")
        if not isinstance(fid, int):
            return False
        row = self.store.get_feedback(fid)
        if row is None:
            return False
        return (
            str(row["message"]) == str(self.backend.current_goal or "")
            and str(row["speaker_person_id"]) == speaker_id
            and str(row["chat_id"]) == str(self.backend.chat_id or "")
        )


def register_feedback_tool(backend: LiveBackend, store: FeedbackStore) -> FeedbackHandler:
    """Register the real `feedback_save` handler and read-back on a LiveBackend."""
    handler = FeedbackHandler(backend, store)
    backend.register(
        "feedback_save",
        handler.handle,
        mutates=True,
        readback=handler.readback,
    )
    return handler
