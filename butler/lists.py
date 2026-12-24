"""Real SQLite-backed household lists (`list_manage`) with dedup and read-back.

Which things are meant is the model's work: it gets one entry per thing to add, and picks from the open entries.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .backend import LiveBackend
from .memories import nearest
from .reminders import TZ_PLUS8, now_plus8, spoken_when

logger = logging.getLogger(__name__)

VALID_BOARDS: tuple[str, ...] = ("todo", "shopping", "craving", "wishlist", "recipe", "bills")
_VALID_BOARD_SET = frozenset(VALID_BOARDS)

BOARD_LABELS_ZH: dict[str, str] = {
    "todo": "待办清单",
    "shopping": "购物清单",
    "craving": "想吃清单",
    "wishlist": "许愿池",
    "recipe": "食谱清单",
    "bills": "账单清单",
}

_LEADING_BULLET_RE = re.compile(r"^\s*(?:\d+[.、\)]\s*|[-•*]\s+)")
_TRAILING_PUNCT = "。.,，、;；!！?？"
_NORM_STRIP_RE = re.compile(r"[\s,，。；;、!！?？\"'“”‘’]+")
_ITEM_ID_RE = re.compile(r"^l(\d+)$", re.IGNORECASE)


def _clean_item_text(raw: str) -> str:
    s = _LEADING_BULLET_RE.sub("", str(raw or "").strip())
    return s.strip().rstrip(_TRAILING_PUNCT).strip()


def clean_entries(raw: Any) -> list[str]:
    """One entry per thing, as given: tidied and without repeats, never taken apart."""
    out: dict[str, str] = {}
    for part in raw if isinstance(raw, list) else [raw]:
        item = _clean_item_text(part)
        if norm := _norm_item_text(item):
            out.setdefault(norm, item)
    return list(out.values())


def _norm_item_text(text: str) -> str:
    return _NORM_STRIP_RE.sub("", str(text or "").strip().lower())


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


class ListStore:
    """Thread-safe and multi-connection-safe SQLite store for household lists."""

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
        board_sql = ", ".join(f"'{b}'" for b in VALID_BOARDS)
        self._conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS list_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS list_items (
                item_id TEXT PRIMARY KEY,
                board TEXT NOT NULL CHECK(board IN ({board_sql})),
                text TEXT NOT NULL,
                text_norm TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                done INTEGER NOT NULL DEFAULT 0 CHECK(done IN (0, 1)),
                added_by_id TEXT NOT NULL,
                added_by_name TEXT NOT NULL,
                added_at_iso TEXT NOT NULL,
                added_at_epoch REAL NOT NULL,
                done_by_id TEXT NOT NULL DEFAULT '',
                done_by_name TEXT NOT NULL DEFAULT '',
                done_at_iso TEXT NOT NULL DEFAULT '',
                done_at_epoch REAL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_list_items_open_dedup
                ON list_items(board, text_norm) WHERE done = 0;
            CREATE INDEX IF NOT EXISTS idx_list_items_board_done
                ON list_items(board, done, added_at_epoch ASC, item_id ASC);
            """
        )

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("清单数据库已经关闭。")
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

    def _next_id_locked(self, conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT value FROM list_meta WHERE key = 'next_seq'").fetchone()
        next_seq = int(row["value"]) if row is not None else 1
        conn.execute(
            "INSERT OR REPLACE INTO list_meta (key, value) VALUES ('next_seq', ?)",
            (str(next_seq + 1),),
        )
        return f"l{next_seq}"

    def add_items(
        self,
        *,
        board: str,
        texts: list[str],
        note: str,
        added_by_id: str,
        added_by_name: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Atomically insert new open items and return (added_rows, existing_rows)."""
        now_dt = self.now()
        now_iso = now_dt.isoformat(timespec="seconds")
        now_epoch = now_dt.timestamp()
        clean_note = str(note or "").strip()
        added: list[dict[str, Any]] = []
        existing: list[dict[str, Any]] = []

        with self._lock:
            with self._write_tx() as conn:
                for raw in texts:
                    text = str(raw or "").strip()
                    norm = _norm_item_text(text)
                    if not text or not norm:
                        continue
                    dup = conn.execute(
                        "SELECT * FROM list_items WHERE board = ? AND text_norm = ? AND done = 0",
                        (board, norm),
                    ).fetchone()
                    if dup is not None:
                        existing.append(dict(dup))
                        continue
                    iid = self._next_id_locked(conn)
                    conn.execute(
                        """
                        INSERT INTO list_items (
                            item_id, board, text, text_norm, note, done,
                            added_by_id, added_by_name, added_at_iso, added_at_epoch
                        )
                        VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                        """,
                        (iid, board, text, norm, clean_note, added_by_id, added_by_name, now_iso, now_epoch),
                    )
                    row = conn.execute("SELECT * FROM list_items WHERE item_id = ?", (iid,)).fetchone()
                    if row is not None:
                        added.append(dict(row))
        return added, existing

    def get_item(self, item_id: str) -> dict[str, Any] | None:
        iid = str(item_id or "").strip().lower()
        if not iid:
            return None
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute("SELECT * FROM list_items WHERE item_id = ?", (iid,)).fetchone()
            return dict(row) if row is not None else None

    def list_items(self, board: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                """
                SELECT * FROM list_items
                WHERE board = ?
                ORDER BY done ASC, added_at_epoch ASC, CAST(SUBSTR(item_id, 2) AS INTEGER) ASC
                """,
                (board,),
            ).fetchall()
        open_rows: list[dict[str, Any]] = []
        done_rows: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            if int(d["done"]) == 0:
                open_rows.append(d)
            else:
                done_rows.append(d)
        return open_rows, done_rows

    def count_open_norm(self, board: str, text_norm: str) -> int:
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM list_items WHERE board = ? AND text_norm = ? AND done = 0",
                (board, text_norm),
            ).fetchone()
            return int(row["n"]) if row is not None else 0

    def mark_done(
        self,
        *,
        board: str,
        item_id: str,
        done_by_id: str,
        done_by_name: str,
    ) -> dict[str, Any] | None:
        now_dt = self.now()
        now_iso = now_dt.isoformat(timespec="seconds")
        now_epoch = now_dt.timestamp()
        iid = str(item_id or "").strip().lower()
        with self._lock:
            with self._write_tx() as conn:
                cur = conn.execute(
                    """
                    UPDATE list_items
                    SET done = 1,
                        done_by_id = ?,
                        done_by_name = ?,
                        done_at_iso = ?,
                        done_at_epoch = ?
                    WHERE board = ? AND item_id = ? AND done = 0
                    """,
                    (done_by_id, done_by_name, now_iso, now_epoch, board, iid),
                )
                if cur.rowcount == 0:
                    return None
                row = conn.execute("SELECT * FROM list_items WHERE item_id = ?", (iid,)).fetchone()
                return dict(row) if row is not None else None

    def remove_item(self, *, board: str, item_id: str) -> dict[str, Any] | None:
        iid = str(item_id or "").strip().lower()
        with self._lock:
            with self._write_tx() as conn:
                row = conn.execute(
                    "SELECT * FROM list_items WHERE board = ? AND item_id = ?",
                    (board, iid),
                ).fetchone()
                if row is None:
                    return None
                conn.execute("DELETE FROM list_items WHERE board = ? AND item_id = ?", (board, iid))
                return dict(row)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> ListStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class ListHandler:
    """LiveBackend handler and read-back checker for `list_manage`."""

    def __init__(self, backend: LiveBackend, store: ListStore) -> None:
        self.backend = backend
        self.store = store

    def _resolve_caller(self) -> tuple[str | None, str]:
        if self.backend.person_registry is not None:
            person = self.backend.person_registry.find_person(self.backend.caller)
            if person is None:
                return None, ""
            return str(person.person_id), str(person.canonical_name)
        caller = str(self.backend.caller or "").strip()
        if not caller:
            return None, ""
        return caller, caller

    def _format_item(
        self,
        row: dict[str, Any],
        now_dt: datetime,
        *,
        position: int | None = None,
    ) -> dict[str, Any]:
        added_dt = _parse_iso_dt(row.get("added_at_iso")) or now_dt
        item: dict[str, Any] = {
            "item_id": str(row["item_id"]),
            "text": str(row["text"]),
            "note": str(row.get("note") or ""),
            "done": bool(int(row.get("done") or 0) == 1),
            "added_by": str(row.get("added_by_name") or ""),
            "added_at": str(row.get("added_at_iso") or ""),
            "when": spoken_when(added_dt, now_dt),
        }
        if position is not None:
            item["position"] = position
        if item["done"]:
            done_dt = _parse_iso_dt(row.get("done_at_iso"))
            item["done_by"] = str(row.get("done_by_name") or "")
            if done_dt is not None:
                item["done_when"] = spoken_when(done_dt, now_dt)
        return item

    def choices(self, message: str) -> dict[str, tuple[str, str, str]]:
        """Label -> (board, item id, text) for the open entries, numbered as `look` shows them."""
        if self._resolve_caller()[0] is None:
            return {}
        found = [
            (f"{BOARD_LABELS_ZH[board]}第{number}项：{row['text']}", (board, str(row["item_id"]), str(row["text"])))
            for board in VALID_BOARDS
            for number, row in enumerate(self.store.list_items(board)[0], 1)
        ]
        embed_fn = getattr(self.backend, "meaning_fn", None) or self.backend.embed_fn
        return dict(found[i] for i in nearest(message, [entry[2] for _, entry in found], embed_fn))

    def _resolve_target(
        self, board: str, ref: str, *, allow_done: bool
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """An entry by its id, or by exactly its own name."""
        raw_ref = str(ref or "").strip()
        if not raw_ref:
            return None, {"ok": False, "status": "failed", "error": "请说明要操作清单里的哪一项。"}
        if _ITEM_ID_RE.match(raw_ref):
            row = self.store.get_item(raw_ref.lower())
            if row is None or row["board"] != board:
                return None, {"ok": False, "status": "not_found", "error": "清单里没有找到这一项。"}
            return row, None
        open_rows, done_rows = self.store.list_items(board)
        for row in [*open_rows, *(done_rows if allow_done else [])]:
            if row["text_norm"] == _norm_item_text(raw_ref):
                return row, None
        return None, {"ok": False, "status": "not_found", "error": "清单里没有找到匹配的项目。"}

    def handle(self, args: dict[str, Any]) -> dict[str, Any]:
        caller_id, caller_name = self._resolve_caller()
        if caller_id is None:
            return {"ok": False, "status": "no_permission", "error": "这件事不在您的权限里，我不能办。"}

        board = str(args.get("board") or "").strip().lower()
        if board not in _VALID_BOARD_SET:
            return {"ok": False, "status": "failed", "error": "不支持这个清单类别。"}
        board_label = BOARD_LABELS_ZH[board]
        action = str(args.get("action") or "").strip().lower()
        now_dt = self.store.now()

        if action == "list":
            open_rows, done_rows = self.store.list_items(board)
            open_out = [self._format_item(r, now_dt, position=i) for i, r in enumerate(open_rows, 1)]
            done_out = [self._format_item(r, now_dt) for r in done_rows]
            res: dict[str, Any] = {
                "ok": True,
                "board": board,
                "board_label": board_label,
                "items": open_out,
                "total": len(open_out),
            }
            if done_out:
                res["done_items"] = done_out
            return res

        if action == "add":
            entries = clean_entries(args.get("text"))
            if not entries:
                return {"ok": False, "status": "failed", "error": "请说明要加到清单里的内容。"}
            note = str(args.get("note") or "").strip()
            added_rows, existing_rows = self.store.add_items(
                board=board,
                texts=entries,
                note=note,
                added_by_id=caller_id,
                added_by_name=caller_name,
            )
            added_out = [self._format_item(r, now_dt) for r in added_rows]
            existing_out = [self._format_item(r, now_dt) for r in existing_rows]

            msg_parts: list[str] = []
            if added_out:
                added_names = "、".join(x["text"] for x in added_out)
                msg_parts.append(f"已加入{board_label}：{added_names}")
            if existing_out:
                dup_names = "、".join(x["text"] for x in existing_out)
                msg_parts.append(f"以下原本已经在{board_label}里，没有重复添加：{dup_names}")

            first_item = added_out[0] if added_out else existing_out[0]
            out: dict[str, Any] = {
                "ok": True,
                "board": board,
                "board_label": board_label,
                "action": "add",
                "item": first_item,
                "added": added_out,
                "existing": existing_out,
                "already_exists": not bool(added_out),
                "message": "；".join(msg_parts) + "。",
                "workflow_complete": True,
            }
            if len(added_out) > 1:
                out["items"] = added_out
            return out

        if action in ("done", "remove"):
            ref = str(args.get("item_id") or "").strip() or str(args.get("text") or "").strip()
            target, err = self._resolve_target(board, ref, allow_done=(action == "remove"))
            if err is not None or target is None:
                return err or {"ok": False, "status": "not_found", "error": "清单里没有找到这一项。"}

            iid = str(target["item_id"])
            if action == "done":
                if int(target.get("done") or 0) == 1:
                    return {"ok": False, "status": "failed", "error": "这一项本来就已经完成了。"}
                updated = self.store.mark_done(
                    board=board,
                    item_id=iid,
                    done_by_id=caller_id,
                    done_by_name=caller_name,
                )
                if updated is None:
                    return {"ok": False, "status": "failed", "error": "标记完成失败，请稍后再试。"}
                formatted = self._format_item(updated, self.store.now())
                return {
                    "ok": True,
                    "board": board,
                    "board_label": board_label,
                    "action": "done",
                    "item_id": iid,
                    "item": formatted,
                    "message": f"已在{board_label}里把「{formatted['text']}」标为完成。",
                    "workflow_complete": True,
                }

            removed = self.store.remove_item(board=board, item_id=iid)
            if removed is None:
                return {"ok": False, "status": "not_found", "error": "清单里没有找到这一项。"}
            formatted_rm = self._format_item(removed, self.store.now())
            return {
                "ok": True,
                "board": board,
                "board_label": board_label,
                "action": "remove",
                "item_id": iid,
                "removed": formatted_rm,
                "message": f"已从{board_label}里移除「{formatted_rm['text']}」。",
                "workflow_complete": True,
            }

        return {"ok": False, "status": "failed", "error": "不支持这个清单操作。"}

    def readback(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        board = str(args.get("board") or "").strip().lower()
        action = str(args.get("action") or "").strip().lower()
        if board not in _VALID_BOARD_SET:
            return False

        if action == "add":
            added = result.get("added") if isinstance(result.get("added"), list) else []
            existing = result.get("existing") if isinstance(result.get("existing"), list) else []
            combined = added + existing
            if not combined:
                return False
            for entry in combined:
                if not isinstance(entry, dict):
                    return False
                iid = str(entry.get("item_id") or "").strip().lower()
                row = self.store.get_item(iid)
                if row is None:
                    return False
                if row["board"] != board or int(row["done"]) != 0:
                    return False
                if row["text"] != entry.get("text"):
                    return False
                if self.store.count_open_norm(board, str(row["text_norm"])) != 1:
                    return False
            return True

        if action == "done":
            iid = str(result.get("item_id") or "").strip().lower()
            if not iid:
                return False
            row = self.store.get_item(iid)
            return row is not None and row["board"] == board and int(row["done"]) == 1

        if action == "remove":
            iid = str(result.get("item_id") or "").strip().lower()
            if not iid:
                return False
            return self.store.get_item(iid) is None

        return False


def register_list_tool(backend: LiveBackend, store: ListStore) -> ListHandler:
    """Register the real `list_manage` handler and read-back on a LiveBackend."""
    handler = ListHandler(backend, store)
    backend.register(
        "list_manage",
        handler.handle,
        read_actions=("list",),
        readback=handler.readback,
    )
    backend.list_choices = handler.choices  # type: ignore[attr-defined]
    return handler
