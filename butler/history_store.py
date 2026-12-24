"""Group B (#10) — Privacy-isolated SQLite FTS5 trigram + hybrid history_search."""

from __future__ import annotations

import heapq
import json
import logging
import math
import re
import sqlite3
import threading
import time
from array import array
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)
_TZ_PLUS8 = timezone(timedelta(hours=8))
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(BUTLER_RUN_TOKEN\s*[:=]\s*)\S+", re.IGNORECASE),
    re.compile(r"(WAHA_API_KEY(?:_PLAIN)?\s*[:=]\s*)\S+", re.IGNORECASE),
    re.compile(r"(api[_-]?key\s*[:=]\s*)\S+", re.IGNORECASE),
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"),
)
_CJK_NOISE = set("的了是在我你他她它这那有什么把给帮请让和跟到去吧吗呢啊呀就还")


def redact_sensitive_text(text: str) -> tuple[str, bool]:
    """Mask credential/token patterns without damaging phone numbers or plates."""
    out = str(text or "")
    redacted = False
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 1:
            new_out, n = pat.subn(r"\1[REDACTED]", out)
        else:
            new_out, n = pat.subn("[REDACTED]", out)
        if n > 0:
            out = new_out
            redacted = True
    return out, redacted


def _parse_bound_epoch(value: str, is_end: bool) -> float | None:
    s = str(value or "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        hms = "23:59:59" if is_end else "00:00:00"
        return datetime.fromisoformat(f"{s}T{hms}+08:00").timestamp()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_TZ_PLUS8)
        return dt.timestamp()
    except ValueError:
        return None


def _query_tokens(query: str) -> list[str]:
    q = str(query or "").strip().lower()
    if not q:
        return []
    tokens = [t for t in re.split(r"[\s,，。；;、/|]+", q) if t]
    for latin in re.findall(r"[a-z0-9]{2,}", q):
        if latin not in tokens:
            tokens.append(latin)
    return tokens


def _cjk_pairs(text: str) -> list[str]:
    """Neighbouring Chinese characters, leaving out the ones that say nothing."""
    runs = re.findall(r"[\u4e00-\u9fff]+", text)
    return [run[i : i + 2] for run in runs for i in range(len(run) - 1) if not _CJK_NOISE & set(run[i : i + 2])]


def _lexical_score(query: str, body: str, sender: str) -> float:
    q = query.strip().lower()
    hay = f"{body} {sender}".lower()
    if not q:
        return 0.0
    score = 0.0
    if q in hay:
        score += 3.0
    for tok in _query_tokens(q):
        if tok in hay:
            score += 1.5
    if bigrams := _cjk_pairs(q):
        hits = sum(1 for bg in bigrams if bg in hay)
        if hits:
            score += 2.0 * (hits / len(bigrams))
    return score


def _fts_phrase(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def _unit(vector: list[float]) -> array:
    """Scaled to length 1, so that the closeness of two is one multiplication."""
    length = math.hypot(*vector) or 1.0
    return array("f", [x / length for x in vector])


class ChatHistoryStore:
    """Thread-safe SQLite WAL + FTS5 trigram chat history store with strict chat_id isolation."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                chat_type TEXT NOT NULL DEFAULT 'dm',
                sender_id TEXT NOT NULL DEFAULT '',
                sender_name TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'user',
                body TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'text',
                wa_msg_id TEXT,
                ts_iso TEXT NOT NULL,
                ts_epoch REAL NOT NULL,
                redacted INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS chat_vectors (
                id INTEGER PRIMARY KEY,
                vector BLOB NOT NULL
            );

            CREATE TABLE IF NOT EXISTS model_turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                chat_type TEXT NOT NULL,
                wa_msg_id TEXT NOT NULL,
                speaker TEXT NOT NULL,
                source TEXT NOT NULL,
                said TEXT NOT NULL,
                model TEXT NOT NULL,
                intent TEXT NOT NULL,
                tools_json TEXT NOT NULL,
                messages_json TEXT NOT NULL,
                ts_iso TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_chat_ts ON chat_messages(chat_id, ts_epoch DESC);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_wa_msg
                ON chat_messages(chat_id, wa_msg_id)
                WHERE wa_msg_id IS NOT NULL AND wa_msg_id != '';
            CREATE VIRTUAL TABLE IF NOT EXISTS chat_messages_fts USING fts5(
                body,
                sender_name,
                content='chat_messages',
                content_rowid='id',
                tokenize='trigram'
            );
            CREATE TRIGGER IF NOT EXISTS chat_messages_ai AFTER INSERT ON chat_messages BEGIN
                INSERT INTO chat_messages_fts(rowid, body, sender_name)
                VALUES (new.id, new.body, new.sender_name);
            END;
            CREATE TRIGGER IF NOT EXISTS chat_messages_ad AFTER DELETE ON chat_messages BEGIN
                INSERT INTO chat_messages_fts(chat_messages_fts, rowid, body, sender_name)
                VALUES ('delete', old.id, old.body, old.sender_name);
            END;
            """
        )
        self._conn.commit()

    def append(
        self,
        chat_id: str,
        body: str,
        sender_name: str = "",
        sender_id: str = "",
        role: str = "user",
        chat_type: str = "dm",
        source: str = "text",
        wa_msg_id: str | None = None,
        ts_iso: str | None = None,
        sensitive: bool = False,
    ) -> int:
        cid = str(chat_id or "").strip()
        if not cid:
            raise ValueError("chat_id is required")
        if sensitive:
            stored_body = "[SENSITIVE_REDACTED]"
            is_redacted = 1
        else:
            stored_body, did_redact = redact_sensitive_text(body)
            is_redacted = 1 if did_redact else 0

        if ts_iso:
            epoch = _parse_bound_epoch(ts_iso, is_end=False)
            if epoch is None:
                dt_now = datetime.now(_TZ_PLUS8)
                epoch = dt_now.timestamp()
                iso_val = dt_now.isoformat(timespec="seconds")
            else:
                iso_val = ts_iso
        else:
            dt_now = datetime.now(_TZ_PLUS8)
            epoch = dt_now.timestamp()
            iso_val = dt_now.isoformat(timespec="seconds")

        msg_id_val = str(wa_msg_id).strip() if wa_msg_id else None
        with self._lock:
            if msg_id_val:
                existing = self._conn.execute(
                    "SELECT id FROM chat_messages WHERE chat_id = ? AND wa_msg_id = ?",
                    (cid, msg_id_val),
                ).fetchone()
                if existing is not None:
                    return int(existing["id"])
            cur = self._conn.execute(
                """
                INSERT INTO chat_messages
                (chat_id, chat_type, sender_id, sender_name, role, body, source, wa_msg_id, ts_iso, ts_epoch, redacted)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    chat_type,
                    sender_id,
                    sender_name,
                    role,
                    stored_body,
                    source,
                    msg_id_val,
                    iso_val,
                    epoch,
                    is_redacted,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def append_turn(
        self, *, chat_id: str, chat_type: str, wa_msg_id: str, speaker: str, source: str, said: str, model: str, sample: dict[str, Any]
    ) -> None:
        """Keep one turn exactly as the model saw it, to check and train the model with later."""
        messages = [{**m, "content": redact_sensitive_text(m["content"])[0]} for m in sample["messages"]]
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO model_turns (chat_id, chat_type, wa_msg_id, speaker, source, said, model, intent,"
                " tools_json, messages_json, ts_iso) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    chat_id,
                    chat_type,
                    wa_msg_id,
                    speaker,
                    source,
                    redact_sensitive_text(said)[0],
                    model,
                    sample["intent"],
                    json.dumps(sample["tools"], ensure_ascii=False),
                    json.dumps(messages, ensure_ascii=False),
                    datetime.now(_TZ_PLUS8).isoformat(timespec="seconds"),
                ),
            )

    def _neighbor_snippet(self, row: sqlite3.Row) -> str:
        return f"[{row['ts_iso']}] {row['sender_name'] or row['role']}: {str(row['body'])[:120]}"

    def _attach_neighbors(self, chat_id: str, row: sqlite3.Row, context_window: int) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": int(row["id"]),
            "ts": row["ts_iso"],
            "sender": row["sender_name"] or row["role"],
            "role": row["role"],
            "source": row["source"],
            "body": str(row["body"])[:220],
        }
        if context_window >= 1:
            rid = int(row["id"])
            ts_ep = float(row["ts_epoch"])
            prev_row = self._conn.execute(
                """
                SELECT id, ts_iso, sender_name, role, body, ts_epoch FROM chat_messages
                WHERE chat_id = ? AND id < ? AND ts_epoch >= ?
                ORDER BY id DESC LIMIT 1
                """,
                (chat_id, rid, ts_ep - 600),
            ).fetchone()
            next_row = self._conn.execute(
                """
                SELECT id, ts_iso, sender_name, role, body, ts_epoch FROM chat_messages
                WHERE chat_id = ? AND id > ? AND ts_epoch <= ?
                ORDER BY id ASC LIMIT 1
                """,
                (chat_id, rid, ts_ep + 600),
            ).fetchone()
            if prev_row is not None:
                item["context_before"] = self._neighbor_snippet(prev_row)
            if next_row is not None:
                item["context_after"] = self._neighbor_snippet(next_row)
        return item

    def read_meaning(
        self, embed_fn: Callable[[list[str]], list[list[float]]], where_sql: str = "1", params: list[Any] | None = None, newest: int = -1
    ) -> None:
        """Keep the vector of every message that has none yet, so that a search only has to embed the question."""
        with self._lock:
            new = self._conn.execute(
                f"SELECT m.id, m.body FROM chat_messages m LEFT JOIN chat_vectors v ON v.id = m.id"
                f" WHERE {where_sql} AND m.redacted = 0 AND v.id IS NULL ORDER BY m.id DESC LIMIT ?",
                [*(params or []), newest],
            ).fetchall()
        for start in range(0, len(new), 32):  # in small lots: one request for thousands would time out
            lot = new[start : start + 32]
            vectors = embed_fn([str(r["body"])[:220] for r in lot])
            with self._lock, self._conn:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO chat_vectors (id, vector) VALUES (?, ?)",
                    [(r["id"], _unit(vector).tobytes()) for r, vector in zip(lot, vectors)],
                )

    def _close_in_meaning(
        self, query: str, where_sql: str, params: list[Any], embed_fn: Callable[[list[str]], list[list[float]]], cap: int
    ) -> list[tuple[float, sqlite3.Row]]:
        try:
            # A reply must not wait for thousands: the older ones are read by the warm-up at the start.
            self.read_meaning(embed_fn, where_sql, params, newest=200)
            asked = _unit(embed_fn([query])[0])
        except Exception as exc:
            logger.warning("Search by meaning failed: %s", type(exc).__name__)
            return []
        with self._lock:
            stored = self._conn.execute(
                f"SELECT m.id, v.vector FROM chat_messages m JOIN chat_vectors v ON v.id = m.id"
                f" WHERE {where_sql} AND m.redacted = 0",
                params,
            ).fetchall()
            scored = ((math.sumprod(asked, array("f", vector)), rid) for rid, vector in stored)
            close = heapq.nlargest(cap, (pair for pair in scored if pair[0] >= 0.58))
            return [(sim, self._conn.execute("SELECT * FROM chat_messages WHERE id = ?", (rid,)).fetchone()) for sim, rid in close]

    def search(
        self,
        chat_id: str,
        query: str = "",
        after: str = "",
        before: str = "",
        limit: int = 5,
        context_window: int = 1,
        embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    ) -> dict[str, Any]:
        cid = str(chat_id or "").strip()
        q = str(query or "").strip()
        cap = min(max(1, int(limit or 5)), 10)
        after_ep = _parse_bound_epoch(after, is_end=False)
        before_ep = _parse_bound_epoch(before, is_end=True)

        time_clauses = ["m.chat_id = ?"]
        time_params: list[Any] = [cid]
        if after_ep is not None:
            time_clauses.append("m.ts_epoch >= ?")
            time_params.append(after_ep)
        if before_ep is not None:
            time_clauses.append("m.ts_epoch <= ?")
            time_params.append(before_ep)
        where_sql = " AND ".join(time_clauses)

        with self._lock:
            # Mode 1: chronological time-range browse
            if not q:
                rows = self._conn.execute(
                    f"SELECT m.* FROM chat_messages m WHERE {where_sql} ORDER BY m.ts_epoch DESC, m.id DESC LIMIT ?",
                    (*time_params, cap),
                ).fetchall()
                matches = [self._attach_neighbors(cid, r, context_window) for r in rows]
                return {
                    "ok": True,
                    "chat_id": cid,
                    "query": "",
                    "total_matches": len(matches),
                    "matches": matches,
                }

            # Mode 2: FTS5 trigram + short-token LIKE + lexical scoring inside strict chat_id
            scored_rows: dict[int, tuple[float, sqlite3.Row]] = {}
            trigram_tokens = [t for t in _query_tokens(q) if len(t) >= 3]
            if len(q) >= 3 and q not in trigram_tokens:
                trigram_tokens.insert(0, q)
            if trigram_tokens:
                fts_expr = " OR ".join(_fts_phrase(t) for t in trigram_tokens[:6])
                try:
                    fts_rows = self._conn.execute(
                        f"""
                        SELECT m.* FROM chat_messages m
                        JOIN chat_messages_fts f ON f.rowid = m.id
                        WHERE chat_messages_fts MATCH ? AND {where_sql}
                        ORDER BY bm25(chat_messages_fts) ASC, m.ts_epoch DESC
                        LIMIT ?
                        """,
                        (fts_expr, *time_params, cap * 4),
                    ).fetchall()
                    for r in fts_rows:
                        sc = max(1.0, _lexical_score(q, r["body"], r["sender_name"]))
                        scored_rows[int(r["id"])] = (sc + 1.0, r)
                except sqlite3.OperationalError:
                    pass

            # Short-token LIKE fallback (handles 1-2 char CJK queries like "密码")
            like_terms = [t for t in _query_tokens(q) if t]
            if q not in like_terms:
                like_terms.insert(0, q)
            like_sql = "SELECT m.* FROM chat_messages m WHERE {} AND ({}) ORDER BY m.ts_epoch DESC, m.id DESC LIMIT ?"

            def like(terms: list[str]) -> list[sqlite3.Row]:
                clauses = " OR ".join("m.body LIKE ? OR m.sender_name LIKE ?" for _ in terms)
                patterns = [f"%{term}%" for term in terms for _ in range(2)]
                return self._conn.execute(like_sql.format(where_sql, clauses), (*time_params, *patterns, cap * 4)).fetchall()

            like_rows = like(like_terms[:4])
            # Chinese has no spaces: when a whole phrase is nowhere, two characters of it standing together will do.
            if not scored_rows and not like_rows and (pairs := _cjk_pairs(q)):
                like_rows = like(pairs[:24])
            for r in like_rows:
                rid = int(r["id"])
                sc = max(0.5, _lexical_score(q, r["body"], r["sender_name"]))
                if rid not in scored_rows or sc > scored_rows[rid][0]:
                    scored_rows[rid] = (sc, r)

        # By meaning, over everything said in the SAME chat, for when the words differ or are in another language.
        if embed_fn is not None and len(scored_rows) < cap:
            for sim, r in self._close_in_meaning(q, where_sql, time_params, embed_fn, cap):
                scored_rows.setdefault(int(r["id"]), (sim, r))

        ranked = sorted(
            scored_rows.values(),
            key=lambda pair: (pair[0], float(pair[1]["ts_epoch"])),
            reverse=True,
        )[:cap]

        with self._lock:
            matches = [self._attach_neighbors(cid, r, context_window) for _, r in ranked]
        return {
            "ok": True,
            "chat_id": cid,
            "query": q,
            "total_matches": len(matches),
            "matches": matches,
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()
