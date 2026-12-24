"""SQLite-backed durable inbox and outbox for the Butler WAHA bridge."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

INBOX_STATUSES = frozenset({"pending", "processing", "done", "interrupted", "failed"})
OUTBOX_STATUSES = frozenset({"sending", "sent", "failed", "unconfirmed"})


class MessageStore:
    """Thread-safe SQLite store for ordered webhook inbox and tracked outbox."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        assert self._conn is not None
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS inbox_messages (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                wa_msg_id TEXT NOT NULL UNIQUE,
                chat_id TEXT NOT NULL,
                chat_type TEXT NOT NULL,
                sender_id TEXT NOT NULL,
                person_id TEXT NOT NULL DEFAULT '',
                caller_name TEXT NOT NULL DEFAULT '',
                push_name TEXT NOT NULL DEFAULT '',
                text TEXT NOT NULL DEFAULT '',
                has_media INTEGER NOT NULL DEFAULT 0,
                media_url TEXT NOT NULL DEFAULT '',
                media_mimetype TEXT NOT NULL DEFAULT '',
                media_filename TEXT NOT NULL DEFAULT '',
                msg_type TEXT NOT NULL DEFAULT '',
                is_voice INTEGER NOT NULL DEFAULT 0,
                is_file_or_image INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL CHECK(status IN ('pending', 'processing', 'done', 'interrupted', 'failed')),
                error_detail TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_inbox_status_seq
                ON inbox_messages(status, seq ASC);

            CREATE TABLE IF NOT EXISTS outbox_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                inbox_seq INTEGER,
                chat_id TEXT NOT NULL,
                text TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('sending', 'sent', 'failed', 'unconfirmed')),
                wa_msg_id TEXT NOT NULL DEFAULT '',
                error_detail TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_outbox_chat_id
                ON outbox_messages(chat_id, id DESC);
            """
        )
        cols = {
            str(r["name"]) for r in self._conn.execute("PRAGMA table_info(inbox_messages)").fetchall()
        }
        if "media_filename" not in cols:
            self._conn.execute(
                "ALTER TABLE inbox_messages ADD COLUMN media_filename TEXT NOT NULL DEFAULT ''"
            )
        if "reply_to_id" not in cols:
            self._conn.execute("ALTER TABLE inbox_messages ADD COLUMN reply_to_id TEXT NOT NULL DEFAULT ''")
        self._conn.commit()

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("消息数据库已经关闭。")
        return self._conn

    def enqueue_inbox(self, msg: dict[str, Any]) -> tuple[bool, int | None]:
        """Insert a message as pending; return (False, None) on duplicate wa_msg_id.

        Non-uniqueness SQLite errors are re-raised so the webhook can reply HTTP 500.
        """
        wa_msg_id = str(msg.get("wa_msg_id") or "").strip()
        if not wa_msg_id:
            raise ValueError("wa_msg_id 不能为空。")
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO inbox_messages (
                        wa_msg_id, chat_id, chat_type, sender_id, person_id, caller_name,
                        push_name, text, has_media, media_url, media_mimetype, media_filename, msg_type,
                        is_voice, is_file_or_image, reply_to_id, status, error_detail, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?, ?)
                    """,
                    (
                        wa_msg_id,
                        str(msg.get("chat_id") or ""),
                        str(msg.get("chat_type") or "dm"),
                        str(msg.get("sender_id") or ""),
                        str(msg.get("person_id") or ""),
                        str(msg.get("caller_name") or ""),
                        str(msg.get("push_name") or ""),
                        str(msg.get("text") or ""),
                        1 if msg.get("has_media") else 0,
                        str(msg.get("media_url") or ""),
                        str(msg.get("media_mimetype") or ""),
                        str(msg.get("media_filename") or ""),
                        str(msg.get("msg_type") or ""),
                        1 if msg.get("is_voice") else 0,
                        1 if msg.get("is_file_or_image") else 0,
                        str(msg.get("reply_to_id") or ""),
                        now,
                        now,
                    ),
                )
                conn.commit()
                return True, int(cur.lastrowid)
            except sqlite3.IntegrityError:
                conn.rollback()
                return False, None

    def recover_on_startup(self) -> list[dict[str, Any]]:
        """Mark stale sending outbox rows unconfirmed and processing inbox rows interrupted."""
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            conn.execute(
                """
                UPDATE outbox_messages
                SET status = 'unconfirmed',
                    error_detail = CASE WHEN error_detail != '' THEN error_detail ELSE 'restarted while sending' END,
                    updated_at = ?
                WHERE status = 'sending'
                """,
                (now,),
            )
            rows = conn.execute(
                "SELECT * FROM inbox_messages WHERE status = 'processing' ORDER BY seq ASC"
            ).fetchall()
            if rows:
                conn.execute(
                    """
                    UPDATE inbox_messages
                    SET status = 'interrupted',
                        error_detail = CASE WHEN error_detail != '' THEN error_detail ELSE 'restarted while processing' END,
                        updated_at = ?
                    WHERE status = 'processing'
                    """,
                    (now,),
                )
            conn.commit()
            return [dict(r) for r in rows]

    def claim_next_pending(self) -> dict[str, Any] | None:
        """Atomically claim the oldest pending inbox row for processing."""
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                "SELECT * FROM inbox_messages WHERE status = 'pending' ORDER BY seq ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            seq = int(row["seq"])
            conn.execute(
                "UPDATE inbox_messages SET status = 'processing', updated_at = ? WHERE seq = ?",
                (now, seq),
            )
            conn.commit()
            data = dict(row)
            data["status"] = "processing"
            data["updated_at"] = now
            return data

    def mark_inbox_status(self, seq: int, status: str, error_detail: str = "") -> None:
        if status not in INBOX_STATUSES:
            raise ValueError(f"无效的收件箱状态：{status}")
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            conn.execute(
                "UPDATE inbox_messages SET status = ?, error_detail = ?, updated_at = ? WHERE seq = ?",
                (status, str(error_detail or ""), now, int(seq)),
            )
            conn.commit()

    def mask_inbox_text(self, seq: int, replacement: str = "[已隐藏密码]") -> None:
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            conn.execute(
                "UPDATE inbox_messages SET text = ?, updated_at = ? WHERE seq = ?",
                (str(replacement), now, int(seq)),
            )
            conn.commit()

    def get_outbox(self, outbox_id: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute("SELECT * FROM outbox_messages WHERE id = ?", (int(outbox_id),)).fetchone()
            return dict(row) if row is not None else None

    def begin_outbox(self, chat_id: str, text: str, inbox_seq: int | None = None) -> int:
        clean_text = str(text or "").strip()
        if not clean_text:
            raise ValueError("不能发送空白消息。")
        cid = str(chat_id or "").strip()
        if not cid:
            raise ValueError("发送目标不能为空。")
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            cur = conn.execute(
                """
                INSERT INTO outbox_messages (
                    inbox_seq, chat_id, text, status, wa_msg_id, error_detail, created_at, updated_at
                )
                VALUES (?, ?, ?, 'sending', '', '', ?, ?)
                """,
                (inbox_seq, cid, clean_text, now, now),
            )
            conn.commit()
            return int(cur.lastrowid)

    def finish_outbox(
        self,
        outbox_id: int,
        status: str,
        wa_msg_id: str = "",
        error_detail: str = "",
    ) -> None:
        if status not in OUTBOX_STATUSES:
            raise ValueError(f"无效的发件箱状态：{status}")
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            conn.execute(
                """
                UPDATE outbox_messages
                SET status = ?, wa_msg_id = ?, error_detail = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, str(wa_msg_id or ""), str(error_detail or ""), now, int(outbox_id)),
            )
            conn.commit()

    def is_ours(self, chat_id: str, message_id: str) -> bool:
        """Whether the butler wrote this message. A quote carries the bare id, sending may have returned true_<chat>_<id>."""
        if not message_id:
            return False
        with self._lock:
            rows = self._conn_or_raise().execute(
                "SELECT wa_msg_id FROM outbox_messages WHERE chat_id = ? AND wa_msg_id <> '' ORDER BY id DESC LIMIT 500", (chat_id,)
            ).fetchall()
        parts = message_id.split("_")
        bare = parts[2] if len(parts) >= 3 else message_id
        return any(bare in str(row["wa_msg_id"]).split("_") for row in rows)

    def last_dm_of(self, person_id: str) -> str:
        """The private chat this person last wrote from; empty if they never did."""
        with self._lock:
            row = self._conn_or_raise().execute(
                "SELECT chat_id FROM inbox_messages WHERE person_id = ? AND chat_type = 'dm' ORDER BY seq DESC LIMIT 1",
                (person_id,),
            ).fetchone()
            return str(row["chat_id"]) if row else ""

    def pending_or_processing_count(self) -> int:
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM inbox_messages WHERE status IN ('pending', 'processing')"
            ).fetchone()
            return int(row["n"])

    def list_inbox(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute("SELECT * FROM inbox_messages ORDER BY seq ASC").fetchall()
            return [dict(r) for r in rows]

    def list_outbox(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute("SELECT * FROM outbox_messages ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
