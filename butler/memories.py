"""Real SQLite-backed private and family memories (`memory_manage`) with privacy isolation and secret refusal."""

from __future__ import annotations

import logging
import math
import re
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .backend import LiveBackend
from .reminders import TZ_PLUS8, now_plus8, spoken_when

logger = logging.getLogger(__name__)

VALID_VISIBILITIES = frozenset({"private", "family"})
VISIBILITY_LABELS_ZH = {"private": "私人记事", "family": "家庭共享记事"}

_REFUSE_SECRET_ZH = "出于安全考虑，这条内容看起来包含密码、银行卡号或密钥这类敏感信息，管家不会帮你存下来。"
_GROUP_FAMILY_ONLY_NOTE = "群聊里只使用家庭共享记事，私人记事不会在群聊里显示。"
_GROUP_SAVED_FAMILY_NOTE = "群聊里只使用家庭共享记事，这条已按家庭共享记事保存。"
_GROUP_PRIVATE_ERR = "群聊里只使用家庭共享记事，私人记事请私聊我处理。"

# The 4B model gets lost in longer lists; beyond this it is given the entries nearest in meaning.
_MOST_CHOICES = 15
_MEMORY_ID_RE = re.compile(r"^m(\d+)$", re.IGNORECASE)

# Secret value-form detectors (strictly structural, no customer word list).
_CARD_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9])\d(?:[\s-]?\d){12,18}(?![A-Za-z0-9])")
_CARD_GROUPED_4444_RE = re.compile(r"(?<![A-Za-z0-9])\d{4}([\s-])\d{4}\1\d{4}\1\d{4}(?![A-Za-z0-9])")
_CARD_GROUPED_465_RE = re.compile(r"(?<![A-Za-z0-9])\d{4}([\s-])\d{6}\1\d{5}(?![A-Za-z0-9])")
_PEM_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*KEY-----")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_API_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_-]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b"
)
_URL_CREDS_RE = re.compile(r"https?://[^/\s:@]+:[^/\s@]+@", re.IGNORECASE)
_ASCII_TOKEN_RE = re.compile(r"[!-~]+")

_BENIGN_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_BENIGN_URL_RE = re.compile(r"^https?://[^\s@]+$", re.IGNORECASE)
_BENIGN_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?)?$"
)
_BENIGN_CURRENCY_UNIT_RE = re.compile(
    r"^(?:RM|USD|SGD|MYR|CNY|HKD|\$|€|£|¥)?\d[\d,]*(?:\.\d+)?"
    r"(?:%|kg|km|cm|mm|ml|mg|gb|mb|tb|hz|ghz|w|kw|v|a|mah)?$",
    re.IGNORECASE,
)
_BENIGN_PHONE_RE = re.compile(r"^\+?\d[\d\s-]{5,15}\d$")
_PASSWORD_SYMBOLS = frozenset("!@#$%^&*~+=?")
_ALNUM_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_STRIP_WRAP_CHARS = "\"'`“”‘’()[]{}<>.,;:!?。，；：！？、（）【】《》"


def _luhn_valid(digits: str) -> bool:
    total = 0
    alt = False
    for ch in reversed(digits):
        d = ord(ch) - 48
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def _shannon_entropy(token: str) -> float:
    if not token:
        return 0.0
    counts = Counter(token)
    length = len(token)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def detect_secret_reason(text: str) -> str | None:
    """Detect passwords, payment cards, and tokens purely by value form (never keyword lists)."""
    s = str(text or "")
    if not s.strip():
        return None

    # 1. Structured credential / key / token forms
    if _PEM_KEY_RE.search(s):
        return "pem_key"
    if _JWT_RE.search(s):
        return "jwt"
    if _API_TOKEN_RE.search(s):
        return "api_token"
    if _URL_CREDS_RE.search(s):
        return "url_credentials"

    # 2. Payment card number forms (Luhn check or standard 4-4-4-4 / 4-6-5 grouping)
    for m in _CARD_CANDIDATE_RE.finditer(s):
        digits = re.sub(r"[\s-]", "", m.group(0))
        if 13 <= len(digits) <= 19 and len(set(digits)) >= 2 and _luhn_valid(digits):
            return "card_luhn"
    for pat in (_CARD_GROUPED_4444_RE, _CARD_GROUPED_465_RE):
        for m in pat.finditer(s):
            digits = re.sub(r"[\s-]", "", m.group(0))
            if len(set(digits)) >= 3:
                return "card_grouped"

    # 3. Password / high-entropy ASCII token forms
    for raw_tok in _ASCII_TOKEN_RE.findall(s):
        tok = raw_tok.strip(_STRIP_WRAP_CHARS)
        if not tok:
            continue
        if (
            _BENIGN_EMAIL_RE.match(tok)
            or _BENIGN_URL_RE.match(tok)
            or _BENIGN_ISO_RE.match(tok)
            or _BENIGN_CURRENCY_UNIT_RE.match(tok)
        ):
            continue
        if _BENIGN_PHONE_RE.match(tok) and sum(ch.isdigit() for ch in tok) <= 12:
            continue

        # Handle simple key:value or key=value without trusting key words.
        parts_to_check = [tok]
        for sep in ("=", ":"):
            if sep in tok:
                _, rhs = tok.split(sep, 1)
                rhs_clean = rhs.strip(_STRIP_WRAP_CHARS)
                if len(rhs_clean) >= 8:
                    parts_to_check.append(rhs_clean)

        for cand in parts_to_check:
            if len(cand) < 8:
                continue
            if (
                _BENIGN_EMAIL_RE.match(cand)
                or _BENIGN_URL_RE.match(cand)
                or _BENIGN_ISO_RE.match(cand)
                or _BENIGN_CURRENCY_UNIT_RE.match(cand)
            ):
                continue

            has_upper = any("A" <= ch <= "Z" for ch in cand)
            has_lower = any("a" <= ch <= "z" for ch in cand)
            has_digit = any("0" <= ch <= "9" for ch in cand)
            has_symbol = any(not ch.isalnum() for ch in cand)
            has_pwd_sym = any(ch in _PASSWORD_SYMBOLS for ch in cand)

            if has_upper and has_lower and has_digit and has_symbol:
                return "password_4class"
            if has_pwd_sym and sum((has_upper, has_lower, has_digit)) >= 2:
                return "password_symbol_3class"
            if _ALNUM_SECRET_RE.match(cand):
                if len(cand) >= 10 and has_upper and has_lower and has_digit:
                    if len(re.findall(r"\d+", cand)) >= 2:
                        return "secret_mixed_runs"
                if len(cand) >= 16 and has_upper and has_lower and has_digit:
                    if _shannon_entropy(cand) >= 3.5:
                        return "secret_high_entropy"
            if len(cand) >= 24 and _HEX_RE.match(cand):
                has_hex_alpha = any(ch.isalpha() for ch in cand)
                if has_digit and has_hex_alpha and len(set(cand.lower())) >= 6:
                    return "secret_hex"

    return None


def is_secret_value(text: str) -> bool:
    return detect_secret_reason(text) is not None


_VECTORS: dict[tuple[Any, str], list[float]] = {}  # the forms are rebuilt for every message; read each entry once


def nearest(query: str, texts: list[str], embed_fn: Callable[[list[str]], list[list[float]]] | None) -> list[int]:
    """Which of the texts to show the model, in their own order: all of a short list, else those nearest in meaning."""
    everything = list(range(len(texts)))
    if len(texts) <= _MOST_CHOICES or embed_fn is None or not query.strip():
        return everything
    new = [t for t in dict.fromkeys(texts) if (embed_fn, t) not in _VECTORS]
    try:
        asked, *vectors = embed_fn([query, *new])
        _VECTORS.update(zip(((embed_fn, t) for t in new), vectors))
    except Exception as exc:
        logger.warning("Search by meaning failed: %s", type(exc).__name__)
        return everything
    closeness = [sum(a * b for a, b in zip(asked, v)) / (math.hypot(*v) or 1.0) for v in (_VECTORS[embed_fn, t] for t in texts)]
    return sorted(sorted(everything, key=closeness.__getitem__, reverse=True)[:_MOST_CHOICES])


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


class MemoryStore:
    """Thread-safe and multi-connection-safe SQLite store for private and family memories."""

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
            CREATE TABLE IF NOT EXISTS memory_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS memories (
                memory_id TEXT PRIMARY KEY,
                owner_person_id TEXT NOT NULL,
                owner_name TEXT NOT NULL,
                visibility TEXT NOT NULL CHECK(visibility IN ('private', 'family')),
                kind TEXT NOT NULL DEFAULT 'note',
                text TEXT NOT NULL,
                deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0, 1)),
                created_at_iso TEXT NOT NULL,
                created_at_epoch REAL NOT NULL,
                updated_at_iso TEXT NOT NULL,
                updated_at_epoch REAL NOT NULL,
                deleted_at_iso TEXT NOT NULL DEFAULT '',
                deleted_at_epoch REAL
            );
            CREATE INDEX IF NOT EXISTS idx_memories_vis_del
                ON memories(visibility, deleted, updated_at_epoch DESC);
            CREATE INDEX IF NOT EXISTS idx_memories_owner
                ON memories(owner_person_id, visibility, deleted);
            """
        )

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("记事数据库已经关闭。")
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
        row = conn.execute("SELECT value FROM memory_meta WHERE key = 'next_seq'").fetchone()
        next_seq = int(row["value"]) if row is not None else 1
        conn.execute(
            "INSERT OR REPLACE INTO memory_meta (key, value) VALUES ('next_seq', ?)",
            (str(next_seq + 1),),
        )
        return f"m{next_seq}"

    def save_memory(
        self,
        *,
        owner_person_id: str,
        owner_name: str,
        visibility: str,
        kind: str,
        text: str,
    ) -> dict[str, Any]:
        now_dt = self.now()
        now_iso = now_dt.isoformat(timespec="seconds")
        now_epoch = now_dt.timestamp()
        clean_kind = str(kind or "note").strip() or "note"
        clean_text = str(text or "").strip()
        with self._lock:
            with self._write_tx() as conn:
                mid = self._next_id_locked(conn)
                conn.execute(
                    """
                    INSERT INTO memories (
                        memory_id, owner_person_id, owner_name, visibility, kind, text,
                        deleted, created_at_iso, created_at_epoch, updated_at_iso, updated_at_epoch
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (
                        mid,
                        owner_person_id,
                        owner_name,
                        visibility,
                        clean_kind,
                        clean_text,
                        now_iso,
                        now_epoch,
                        now_iso,
                        now_epoch,
                    ),
                )
                row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (mid,)).fetchone()
                return dict(row)

    def get_memory(self, memory_id: str) -> dict[str, Any] | None:
        mid = str(memory_id or "").strip().lower()
        if not mid:
            return None
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (mid,)).fetchone()
            return dict(row) if row is not None else None

    def _fetch_visible_rows(
        self,
        *,
        caller_id: str,
        chat_type: str,
        visibility: str | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        is_dm = chat_type == "dm"
        clauses: list[str] = []
        params: list[Any] = []
        if is_dm:
            if visibility == "private":
                clauses.append("visibility = 'private' AND owner_person_id = ?")
                params.append(caller_id)
            elif visibility == "family":
                clauses.append("visibility = 'family'")
            else:
                clauses.append("(visibility = 'family' OR (visibility = 'private' AND owner_person_id = ?))")
                params.append(caller_id)
        else:
            clauses.append("visibility = 'family'")
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        where_sql = " AND ".join(clauses)
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                f"""
                SELECT * FROM memories
                WHERE {where_sql}
                ORDER BY updated_at_epoch DESC, CAST(SUBSTR(memory_id, 2) AS INTEGER) DESC
                """,
                tuple(params),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_visible(
        self,
        *,
        caller_id: str,
        chat_type: str,
        visibility: str | None = None,
        kind: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        rows = self._fetch_visible_rows(
            caller_id=caller_id,
            chat_type=chat_type,
            visibility=visibility,
            kind=kind,
        )
        active = [r for r in rows if int(r["deleted"]) == 0]
        deleted = [r for r in rows if int(r["deleted"]) == 1]
        return active, deleted

    def update_memory(
        self,
        *,
        memory_id: str,
        text: str | None = None,
        kind: str | None = None,
        visibility: str | None = None,
    ) -> dict[str, Any] | None:
        mid = str(memory_id or "").strip().lower()
        now_dt = self.now()
        now_iso = now_dt.isoformat(timespec="seconds")
        now_epoch = now_dt.timestamp()
        with self._lock:
            with self._write_tx() as conn:
                existing = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (mid,)).fetchone()
                if existing is None or int(existing["deleted"]) != 0:
                    return None
                new_text = str(text).strip() if text is not None else str(existing["text"])
                new_kind = str(kind).strip() if kind is not None else str(existing["kind"])
                new_vis = str(visibility).strip() if visibility is not None else str(existing["visibility"])
                conn.execute(
                    """
                    UPDATE memories
                    SET text = ?, kind = ?, visibility = ?, updated_at_iso = ?, updated_at_epoch = ?
                    WHERE memory_id = ? AND deleted = 0
                    """,
                    (new_text, new_kind, new_vis, now_iso, now_epoch, mid),
                )
                row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (mid,)).fetchone()
                return dict(row) if row is not None else None

    def delete_memory(self, *, memory_id: str) -> dict[str, Any] | None:
        """Soft-delete only: mark deleted=1 without removing the database row."""
        mid = str(memory_id or "").strip().lower()
        now_dt = self.now()
        now_iso = now_dt.isoformat(timespec="seconds")
        now_epoch = now_dt.timestamp()
        with self._lock:
            with self._write_tx() as conn:
                cur = conn.execute(
                    """
                    UPDATE memories
                    SET deleted = 1,
                        deleted_at_iso = ?,
                        deleted_at_epoch = ?,
                        updated_at_iso = ?,
                        updated_at_epoch = ?
                    WHERE memory_id = ? AND deleted = 0
                    """,
                    (now_iso, now_epoch, now_iso, now_epoch, mid),
                )
                if cur.rowcount == 0:
                    return None
                row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (mid,)).fetchone()
                return dict(row) if row is not None else None

    def restore_memory(self, *, memory_id: str) -> dict[str, Any] | None:
        mid = str(memory_id or "").strip().lower()
        now_dt = self.now()
        now_iso = now_dt.isoformat(timespec="seconds")
        now_epoch = now_dt.timestamp()
        with self._lock:
            with self._write_tx() as conn:
                cur = conn.execute(
                    """
                    UPDATE memories
                    SET deleted = 0,
                        deleted_at_iso = '',
                        deleted_at_epoch = NULL,
                        updated_at_iso = ?,
                        updated_at_epoch = ?
                    WHERE memory_id = ? AND deleted = 1
                    """,
                    (now_iso, now_epoch, mid),
                )
                if cur.rowcount == 0:
                    return None
                row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (mid,)).fetchone()
                return dict(row) if row is not None else None

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> MemoryStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class MemoryHandler:
    """LiveBackend handler and read-back checker for `memory_manage`."""

    def __init__(self, backend: LiveBackend, store: MemoryStore) -> None:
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

    def _format_memory(self, row: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        updated_dt = _parse_iso_dt(row.get("updated_at_iso")) or now_dt
        vis = str(row["visibility"])
        return {
            "memory_id": str(row["memory_id"]),
            "text": str(row["text"]),
            "kind": str(row.get("kind") or "note"),
            "visibility": vis,
            "visibility_label": VISIBILITY_LABELS_ZH.get(vis, "记事"),
            "owner": str(row.get("owner_name") or ""),
            "updated_at": str(row.get("updated_at_iso") or ""),
            "when": spoken_when(updated_dt, now_dt),
            "deleted": bool(int(row.get("deleted") or 0) == 1),
        }

    def _nearest(self, query: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        embed_fn = getattr(self.backend, "meaning_fn", None) or self.backend.embed_fn
        return [rows[i] for i in nearest(query, [str(r["text"]) for r in rows], embed_fn)]

    def choices(self, message: str) -> dict[str, str]:
        """Text -> id of the memories this person can see here."""
        caller_id, _ = self._resolve_caller()
        if caller_id is None:
            return {}
        chat_type = str(self.backend.chat_type or "dm").strip().lower()
        rows = self.store.list_visible(caller_id=caller_id, chat_type=chat_type)[0]
        return {str(r["text"]): str(r["memory_id"]) for r in self._nearest(message, rows)}

    def handle(self, args: dict[str, Any]) -> dict[str, Any]:
        caller_id, caller_name = self._resolve_caller()
        if caller_id is None:
            return {"ok": False, "status": "no_permission", "error": "这件事不在您的权限里，我不能办。"}

        action = str(args.get("action") or "").strip().lower()
        chat_type = str(self.backend.chat_type or "dm").strip().lower()
        is_group = chat_type != "dm"
        raw_vis = args.get("visibility")
        vis_arg = str(raw_vis).strip().lower() if raw_vis is not None and str(raw_vis).strip() else None
        if vis_arg is not None and vis_arg not in VALID_VISIBILITIES:
            return {"ok": False, "status": "failed", "error": "不支持这个可见范围设置。"}
        kind_arg = str(args.get("kind")).strip() if args.get("kind") is not None and str(args.get("kind")).strip() else None
        now_dt = self.store.now()

        if is_group and vis_arg == "private":
            return {"ok": False, "status": "no_permission", "error": _GROUP_PRIVATE_ERR}

        if action in ("list", "search"):
            active_rows, deleted_rows = self.store.list_visible(
                caller_id=caller_id,
                chat_type=chat_type,
                visibility=vis_arg,
                kind=kind_arg,
            )
            if action == "search":  # no word matching: the model reads them and finds what was asked
                active_rows = self._nearest(str(args.get("query") or args.get("text") or ""), active_rows)
            res: dict[str, Any] = {
                "ok": True,
                "memories": [self._format_memory(r, now_dt) for r in active_rows],
            }
            if deleted_rows:
                res["deleted"] = [self._format_memory(r, now_dt) for r in deleted_rows]
            if is_group:
                res["scope"] = "family_only"
                res["note"] = _GROUP_FAMILY_ONLY_NOTE
            return res

        if action == "save":
            text = str(args.get("text") or "").strip()
            if not text:
                return {"ok": False, "status": "failed", "error": "请说明要记下什么内容。"}
            secret_reason = detect_secret_reason(text)
            if secret_reason is not None:
                logger.info("Refused saving secret-like memory (reason=%s, caller=%s)", secret_reason, caller_id)
                return {"ok": False, "status": "failed", "error": _REFUSE_SECRET_ZH}
            if is_group:
                visibility = "family"
            else:
                visibility = vis_arg if vis_arg is not None else "private"
            kind = kind_arg or "note"
            row = self.store.save_memory(
                owner_person_id=caller_id,
                owner_name=caller_name,
                visibility=visibility,
                kind=kind,
                text=text,
            )
            payload = self._format_memory(row, self.store.now())
            out: dict[str, Any] = {
                "ok": True,
                "action": "save",
                "memory_id": payload["memory_id"],
                "visibility": visibility,
                "visibility_label": VISIBILITY_LABELS_ZH[visibility],
                "memory": payload,
                "workflow_complete": True,
            }
            if is_group:
                out["scope"] = "family_only"
                out["note"] = _GROUP_SAVED_FAMILY_NOTE
            return out

        if action in ("update", "delete", "restore"):
            mid = str(args.get("memory_id") or "").strip().lower()
            words = str(args.get("query") or (args.get("text") if action != "update" else "") or "").strip()
            if not _MEMORY_ID_RE.match(mid) and words:
                active_rows, deleted_rows = self.store.list_visible(caller_id=caller_id, chat_type=chat_type)
                rows = deleted_rows if action == "restore" else active_rows
                mid = next((str(r["memory_id"]) for r in rows if str(r["text"]) == words), "")
            if not mid or not _MEMORY_ID_RE.match(mid):
                return {"ok": False, "status": "not_found", "error": "没有找到这条记事。"}
            target = self.store.get_memory(mid)
            if target is None:
                return {"ok": False, "status": "not_found", "error": "没有找到这条记事。"}

            is_private = str(target["visibility"]) == "private"
            is_owner_of_mem = str(target["owner_person_id"]) == caller_id
            # Private memories are strictly invisible to everyone except their owner (even house owner).
            if is_private and not is_owner_of_mem:
                return {"ok": False, "status": "not_found", "error": "没有找到这条记事。"}
            if is_group and is_private:
                return {"ok": False, "status": "no_permission", "error": _GROUP_PRIVATE_ERR}

            if action == "update":
                if int(target["deleted"]) != 0:
                    return {"ok": False, "status": "failed", "error": "这条记事已经删掉了，请先恢复后再修改。"}
                new_text = str(args["text"]).strip() if "text" in args and args["text"] is not None else None
                if new_text is not None:
                    if not new_text:
                        return {"ok": False, "status": "failed", "error": "记事内容不能为空。"}
                    secret_reason = detect_secret_reason(new_text)
                    if secret_reason is not None:
                        logger.info(
                            "Refused updating secret-like memory (reason=%s, caller=%s)",
                            secret_reason,
                            caller_id,
                        )
                        return {"ok": False, "status": "failed", "error": _REFUSE_SECRET_ZH}
                if vis_arg == "private" and not is_private and not is_owner_of_mem:
                    return {
                        "ok": False,
                        "status": "no_permission",
                        "error": "只有保存这条记事的本人才可以把它改成私人记事。",
                    }
                if new_text is None and kind_arg is None and vis_arg is None:
                    return {"ok": False, "status": "failed", "error": "请说明要把这条记事改成什么。"}
                updated = self.store.update_memory(
                    memory_id=mid,
                    text=new_text,
                    kind=kind_arg,
                    visibility=vis_arg,
                )
                if updated is None:
                    return {"ok": False, "status": "failed", "error": "修改记事失败，请稍后再试。"}
                payload = self._format_memory(updated, self.store.now())
                return {
                    "ok": True,
                    "action": "update",
                    "memory_id": mid,
                    "visibility": payload["visibility"],
                    "memory": payload,
                    "workflow_complete": True,
                }

            if action == "delete":
                if int(target["deleted"]) == 1:
                    return {"ok": False, "status": "failed", "error": "这条记事已经删过了。"}
                deleted = self.store.delete_memory(memory_id=mid)
                if deleted is None:
                    return {"ok": False, "status": "failed", "error": "删除记事失败，请稍后再试。"}
                payload = self._format_memory(deleted, self.store.now())
                return {
                    "ok": True,
                    "action": "delete",
                    "memory_id": mid,
                    "memory": payload,
                    "workflow_complete": True,
                }

            # restore
            if int(target["deleted"]) == 0:
                return {"ok": False, "status": "failed", "error": "这条记事本来就没有被删，不需要恢复。"}
            restored = self.store.restore_memory(memory_id=mid)
            if restored is None:
                return {"ok": False, "status": "failed", "error": "恢复记事失败，请稍后再试。"}
            payload = self._format_memory(restored, self.store.now())
            return {
                "ok": True,
                "action": "restore",
                "memory_id": mid,
                "memory": payload,
                "workflow_complete": True,
            }

        return {"ok": False, "status": "failed", "error": "不支持这个记事操作。"}

    def readback(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        action = str(args.get("action") or "").strip().lower()
        mid = str(result.get("memory_id") or args.get("memory_id") or "").strip().lower()
        if not mid:
            return False
        row = self.store.get_memory(mid)
        if row is None:
            return False
        if action == "delete":
            # Soft delete: row MUST still exist with deleted=1.
            return int(row["deleted"]) == 1
        if action == "restore":
            return int(row["deleted"]) == 0
        if action in ("save", "update"):
            payload = result.get("memory")
            if not isinstance(payload, dict):
                return False
            if int(row["deleted"]) != 0:
                return False
            if row["text"] != payload.get("text"):
                return False
            if row["kind"] != payload.get("kind"):
                return False
            if row["visibility"] != payload.get("visibility"):
                return False
            if action == "save":
                caller_id, _ = self._resolve_caller()
                if caller_id is None or row["owner_person_id"] != caller_id:
                    return False
            return True
        return False


def register_memory_tool(backend: LiveBackend, store: MemoryStore) -> MemoryHandler:
    """Register the real `memory_manage` handler and read-back on a LiveBackend."""
    handler = MemoryHandler(backend, store)
    backend.register(
        "memory_manage",
        handler.handle,
        read_actions=("list", "search"),
        readback=handler.readback,
    )
    backend.memory_choices = handler.choices  # type: ignore[attr-defined]
    return handler
