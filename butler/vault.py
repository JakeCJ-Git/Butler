"""SQLite-backed family document vault, 24h staged uploads, and real tool handlers."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .backend import LiveBackend
from .files import (
    DEFAULT_MAX_FILE_BYTES,
    FileTypeInfo,
    OcrEngine,
    RapidOcrEngine,
    detect_expiry_dates,
    VirusScanner,
    check_incoming_file,
    compute_file_sha256,
    compute_sha256,
    detect_identity_document,
    extract_content,
    spoken_date_zh,
)
from .memories import _MOST_CHOICES
from .reminders import TZ_PLUS8, now_plus8, spoken_when
from .waha_adapter import _extract_wa_msg_id, _is_timeout_exc

logger = logging.getLogger(__name__)

STAGED_TTL_SECONDS = 24 * 60 * 60
# qwen3-embedding's own question format. The right document came first in 8 of 10 questions, but its score overlaps
# with that of wrong ones, so the closest few go to the model, which reads how they begin and decides.
_MEANING_QUESTION = "Instruct: Given a request, find the document it asks for\nQuery: "
_CONTENTS_SHOWN = 1000  # characters; reaches the summary of a paper, whose title page alone took 400
_PIECES_RE = re.compile(r"[\s,，。；;、/|的]+")  # 客厅的保单 is written 客厅保单
_SPLIT_TAGS_RE = re.compile(r"[,，;；、\s]+")
_PW_PREFIX_RE = re.compile(
    r"^(?:密码(?:是|为)?|口令(?:是|为)?|password|pwd|pass)\s*[:：=]?\s*(.+)$",
    re.IGNORECASE,
)


def _ext_for_kind(kind: str) -> str:
    return {
        "pdf": ".pdf",
        "jpeg": ".jpg",
        "png": ".png",
        "webp": ".webp",
    }.get(kind, ".bin")


def _mime_for_kind(kind: str) -> str:
    return {
        "pdf": "application/pdf",
        "jpeg": "image/jpeg",
        "png": "image/png",
        "webp": "image/webp",
    }.get(kind, "application/octet-stream")


def _parse_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        items = [str(x or "").strip() for x in raw]
    else:
        items = [t.strip() for t in _SPLIT_TAGS_RE.split(str(raw or ""))]
    out: list[str] = []
    for item in items:
        if item and item not in out:
            out.append(item)
    return out


def _safe_unlink(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists():
            path.unlink()
    except OSError:
        logger.warning("Failed to remove temporary file %s", path.name)


def _write_file_atomic_verified(
    directory: Path,
    target_name: str,
    data: bytes,
    expected_sha256: str,
) -> Path:
    """Write bytes to a temp file, fsync, atomically replace, and re-read to verify sha256."""
    directory.mkdir(parents=True, exist_ok=True)
    tmp_path = directory / f".tmp_{uuid.uuid4().hex}"
    target_path = directory / target_name
    created_target = False
    try:
        with tmp_path.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target_path)
        created_target = True
        actual_sha = compute_file_sha256(target_path)
        if actual_sha != expected_sha256:
            raise OSError("sha256 mismatch after write")
        return target_path
    except Exception:
        _safe_unlink(tmp_path)
        if created_target:
            _safe_unlink(target_path)
        raise


def _disk_error_message(exc: BaseException) -> str:
    if isinstance(exc, PermissionError):
        return "存储位置现在是只读的，没法写入，这个文件没有保存下来。"
    errno_val = getattr(exc, "errno", None)
    if errno_val == 28:  # ENOSPC
        return "存储空间已经满了，这个文件没有保存下来。"
    if errno_val in (30, 13):  # EROFS / EACCES
        return "存储位置现在不能写入，这个文件没有保存下来。"
    return "写入文件时出错了，这个文件没有保存下来。"


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _contains(piece: str, hay: str) -> bool:
    """Letters and digits match as whole words, as search engines do: "ic" is not in "certificate"."""
    start = r"(?<![a-z0-9])" if piece[:1].isascii() and piece[:1].isalnum() else ""
    end = r"(?![a-z0-9])" if piece[-1:].isascii() and piece[-1:].isalnum() else ""
    return re.search(f"{start}{re.escape(piece)}{end}", hay) is not None


def _match_score(query: str, hay: str) -> float:
    """How much of what was asked is written in the document, in any order. Likeness in meaning is the model's part."""
    hay = str(hay or "").lower()
    pieces = [p for p in _PIECES_RE.split(str(query or "").strip().lower()) if p]
    hits = sum(1 for p in pieces if _contains(p, hay))
    return hits / len(pieces) if hits else 0.0


def _extract_password_candidates(text: str) -> tuple[list[str], bool]:
    """Return (candidate_passwords, explicit_password_cue)."""
    raw = str(text or "").strip()
    if not raw:
        return [], False
    cands: list[str] = []
    m = _PW_PREFIX_RE.match(raw)
    explicit = m is not None
    if m is not None:
        val = m.group(1).strip().strip("`'\"“”‘’「」")
        if val:
            cands.append(val)
    if raw not in cands:
        cands.append(raw)
    return cands, explicit


def _looks_like_password_attempt(text: str, explicit_cue: bool) -> bool:
    if explicit_cue:
        return True
    s = str(text or "").strip()
    if not s or len(s) > 64:
        return False
    cjk_count = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    if cjk_count >= 4:
        return False
    if any(ch.isspace() for ch in s):
        return False
    return True


def _epoch_to_when(epoch: float, now_dt: datetime) -> str:
    dt = datetime.fromtimestamp(float(epoch), tz=TZ_PLUS8)
    return spoken_when(dt, now_dt)


@dataclass(frozen=True)
class StageOutcome:
    ok: bool
    reason: str
    user_message: str
    staging_id: str = ""
    locked_pdf: bool = False
    is_identity_doc: bool = False
    suggested_label: str = ""
    expiry_iso: str = ""
    expiry_when: str = ""
    filename: str = ""
    ocr_used: bool = False
    beginning: str = ""
    is_image: bool = False  # by the file's real content


@dataclass(frozen=True)
class UnlockOutcome:
    attempted: bool
    unlocked: bool
    wrong_password: bool = False
    staging_id: str = ""
    pending_caption: str = ""
    filename: str = ""
    is_identity_doc: bool = False
    expiry_iso: str = ""
    expiry_when: str = ""
    user_message: str = ""
    beginning: str = ""


def _beginning(extracted: Any) -> str:
    """How a new file begins, so it can be named. Personal papers show only what kind they are."""
    if extracted.is_identity_doc:
        return str(extracted.suggested_label)
    return " ".join(str(extracted.text).split())[: _CONTENTS_SHOWN // 3]


class VaultStore:
    """Thread-safe SQLite store + disk storage for staged uploads and saved vault files."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        vault_dir: str | Path | None = None,
        staging_dir: str | Path | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self._now_fn = now_fn
        self._lock = threading.Lock()
        if self.db_path != ":memory:":
            base_dir = Path(self.db_path).resolve().parent
            base_dir.mkdir(parents=True, exist_ok=True)
            self.vault_dir = Path(vault_dir) if vault_dir is not None else base_dir / "vault"
            self.staging_dir = Path(staging_dir) if staging_dir is not None else base_dir / "vault_staged"
        else:
            if vault_dir is None or staging_dir is None:
                raise ValueError("内存模式下必须指定 vault_dir 和 staging_dir。")
            self.vault_dir = Path(vault_dir)
            self.staging_dir = Path(staging_dir)
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)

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
            CREATE TABLE IF NOT EXISTS vault_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS staged_uploads (
                staging_id TEXT PRIMARY KEY,
                owner_person_id TEXT NOT NULL,
                owner_name TEXT NOT NULL DEFAULT '',
                chat_id TEXT NOT NULL,
                chat_type TEXT NOT NULL DEFAULT 'dm',
                original_filename TEXT NOT NULL DEFAULT '',
                stored_name TEXT NOT NULL,
                file_kind TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                extracted_text TEXT NOT NULL DEFAULT '',
                locked_pdf INTEGER NOT NULL DEFAULT 0,
                ocr_used INTEGER NOT NULL DEFAULT 0,
                is_identity_doc INTEGER NOT NULL DEFAULT 0,
                suggested_label TEXT NOT NULL DEFAULT '',
                detected_expiry_iso TEXT NOT NULL DEFAULT '',
                pending_caption TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'staged'
                    CHECK(status IN ('staged', 'saved', 'expired', 'discarded')),
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_staged_owner_status
                ON staged_uploads(owner_person_id, status, expires_at);

            CREATE TABLE IF NOT EXISTS vault_documents (
                doc_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                safe_label TEXT NOT NULL,
                owner_person_id TEXT NOT NULL,
                owner_name TEXT NOT NULL DEFAULT '',
                visibility TEXT NOT NULL CHECK(visibility IN ('shared', 'private')),
                sensitive INTEGER NOT NULL DEFAULT 0,
                tags_json TEXT NOT NULL DEFAULT '[]',
                extracted_text TEXT NOT NULL DEFAULT '',
                file_kind TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                stored_name TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                deleted INTEGER NOT NULL DEFAULT 0,
                deleted_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_vault_owner_vis_del
                ON vault_documents(owner_person_id, visibility, deleted);
            """
        )
        self._conn.commit()

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("档案数据库已经关闭。")
        return self._conn

    def now(self) -> datetime:
        return now_plus8(self._now_fn)

    def _now_ts(self) -> float:
        return self.now().timestamp()

    def _next_id_locked(self, conn: sqlite3.Connection, meta_key: str, prefix: str) -> str:
        row = conn.execute("SELECT value FROM vault_meta WHERE key = ?", (meta_key,)).fetchone()
        next_seq = int(row["value"]) if row is not None else 1
        conn.execute(
            "INSERT OR REPLACE INTO vault_meta (key, value) VALUES (?, ?)",
            (meta_key, str(next_seq + 1)),
        )
        return f"{prefix}_{next_seq}"

    def cleanup_expired_staged(self, now_ts: float | None = None) -> int:
        ts = self._now_ts() if now_ts is None else float(now_ts)
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                """
                SELECT staging_id, stored_name FROM staged_uploads
                WHERE status = 'staged' AND expires_at <= ?
                """,
                (ts,),
            ).fetchall()
            if not rows:
                return 0
            for row in rows:
                _safe_unlink(self.staging_dir / str(row["stored_name"]))
                conn.execute(
                    "UPDATE staged_uploads SET status = 'expired', updated_at = ? WHERE staging_id = ?",
                    (ts, str(row["staging_id"])),
                )
            conn.commit()
            return len(rows)

    def create_staged_upload(
        self,
        *,
        owner_person_id: str,
        owner_name: str,
        chat_id: str,
        chat_type: str,
        original_filename: str,
        file_type: FileTypeInfo,
        data: bytes,
        sha256: str,
        extracted_text: str = "",
        locked_pdf: bool = False,
        ocr_used: bool = False,
        is_identity_doc: bool = False,
        suggested_label: str = "",
        detected_expiry_iso: str = "",
        pending_caption: str = "",
    ) -> dict[str, Any]:
        ts = self._now_ts()
        expires_at = ts + STAGED_TTL_SECONDS
        with self._lock:
            conn = self._conn_or_raise()
            staging_id = self._next_id_locked(conn, "next_staged_seq", "stg")
            stored_name = f"{staging_id}_{uuid.uuid4().hex[:12]}{file_type.ext}"
            target_path = _write_file_atomic_verified(self.staging_dir, stored_name, data, sha256)
            try:
                conn.execute(
                    """
                    INSERT INTO staged_uploads (
                        staging_id, owner_person_id, owner_name, chat_id, chat_type,
                        original_filename, stored_name, file_kind, mime_type, size_bytes,
                        sha256, extracted_text, locked_pdf, ocr_used, is_identity_doc,
                        suggested_label, detected_expiry_iso, pending_caption, status,
                        created_at, expires_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'staged', ?, ?, ?)
                    """,
                    (
                        staging_id,
                        owner_person_id,
                        owner_name,
                        chat_id,
                        chat_type,
                        str(original_filename or ""),
                        stored_name,
                        file_type.kind,
                        file_type.mime_type,
                        len(data),
                        sha256,
                        str(extracted_text or ""),
                        1 if locked_pdf else 0,
                        1 if ocr_used else 0,
                        1 if is_identity_doc else 0,
                        str(suggested_label or ""),
                        str(detected_expiry_iso or ""),
                        str(pending_caption or ""),
                        ts,
                        expires_at,
                        ts,
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                _safe_unlink(target_path)
                raise
            row = conn.execute(
                "SELECT * FROM staged_uploads WHERE staging_id = ?", (staging_id,)
            ).fetchone()
            return dict(row)

    def list_active_staged(self, owner_person_id: str) -> list[dict[str, Any]]:
        self.cleanup_expired_staged()
        ts = self._now_ts()
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                """
                SELECT * FROM staged_uploads
                WHERE owner_person_id = ? AND status = 'staged' AND expires_at > ?
                ORDER BY created_at DESC, staging_id DESC
                """,
                (owner_person_id, ts),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_staged(self, staging_id: str, owner_person_id: str | None = None) -> dict[str, Any] | None:
        self.cleanup_expired_staged()
        with self._lock:
            conn = self._conn_or_raise()
            if owner_person_id is not None:
                row = conn.execute(
                    "SELECT * FROM staged_uploads WHERE staging_id = ? AND owner_person_id = ?",
                    (staging_id, owner_person_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM staged_uploads WHERE staging_id = ?",
                    (staging_id,),
                ).fetchone()
            return dict(row) if row is not None else None

    def get_latest_locked_staged(self, owner_person_id: str) -> dict[str, Any] | None:
        self.cleanup_expired_staged()
        ts = self._now_ts()
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                """
                SELECT * FROM staged_uploads
                WHERE owner_person_id = ? AND status = 'staged' AND locked_pdf = 1 AND expires_at > ?
                ORDER BY created_at DESC, staging_id DESC
                LIMIT 1
                """,
                (owner_person_id, ts),
            ).fetchone()
            return dict(row) if row is not None else None

    def update_staged_extracted(
        self,
        *,
        staging_id: str,
        extracted_text: str,
        ocr_used: bool,
        is_identity_doc: bool,
        suggested_label: str,
        detected_expiry_iso: str,
    ) -> dict[str, Any] | None:
        ts = self._now_ts()
        with self._lock:
            conn = self._conn_or_raise()
            cur = conn.execute(
                """
                UPDATE staged_uploads
                SET extracted_text = ?,
                    locked_pdf = 0,
                    ocr_used = ?,
                    is_identity_doc = ?,
                    suggested_label = ?,
                    detected_expiry_iso = ?,
                    updated_at = ?
                WHERE staging_id = ? AND status = 'staged'
                """,
                (
                    str(extracted_text or ""),
                    1 if ocr_used else 0,
                    1 if is_identity_doc else 0,
                    str(suggested_label or ""),
                    str(detected_expiry_iso or ""),
                    ts,
                    staging_id,
                ),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return None
            conn.commit()
            row = conn.execute(
                "SELECT * FROM staged_uploads WHERE staging_id = ?", (staging_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def save_from_staged(
        self,
        *,
        staging_id: str,
        owner_person_id: str,
        title: str,
        safe_label: str,
        visibility: str,
        sensitive: bool,
        tags: list[str],
    ) -> dict[str, Any]:
        """Atomically copy staged bytes to data/vault/, verify sha256 read-back, then insert row."""
        self.cleanup_expired_staged()
        ts = self._now_ts()
        with self._lock:
            conn = self._conn_or_raise()
            staged = conn.execute(
                """
                SELECT * FROM staged_uploads
                WHERE staging_id = ? AND owner_person_id = ? AND status = 'staged' AND expires_at > ?
                """,
                (staging_id, owner_person_id, ts),
            ).fetchone()
            if staged is None:
                raise KeyError(f"staged upload not found or expired: {staging_id}")

            staged_path = self.staging_dir / str(staged["stored_name"])
            if not staged_path.is_file():
                raise FileNotFoundError(f"staged file missing: {staged['stored_name']}")
            data = staged_path.read_bytes()
            expected_sha = str(staged["sha256"])
            actual_src_sha = compute_sha256(data)
            if actual_src_sha != expected_sha:
                raise OSError("staged file checksum mismatch")

            doc_id = self._next_id_locked(conn, "next_doc_seq", "doc")
            ext = _ext_for_kind(str(staged["file_kind"]))
            stored_name = f"{doc_id}_{uuid.uuid4().hex[:12]}{ext}"
            target_path = _write_file_atomic_verified(self.vault_dir, stored_name, data, expected_sha)
            try:
                conn.execute(
                    """
                    INSERT INTO vault_documents (
                        doc_id, title, safe_label, owner_person_id, owner_name,
                        visibility, sensitive, tags_json, extracted_text,
                        file_kind, mime_type, stored_name, size_bytes, sha256,
                        deleted, deleted_at, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?)
                    """,
                    (
                        doc_id,
                        title,
                        safe_label,
                        owner_person_id,
                        str(staged["owner_name"]),
                        visibility,
                        1 if sensitive else 0,
                        json.dumps(tags, ensure_ascii=False),
                        str(staged["extracted_text"]),
                        str(staged["file_kind"]),
                        str(staged["mime_type"]),
                        stored_name,
                        len(data),
                        expected_sha,
                        ts,
                        ts,
                    ),
                )
                conn.execute(
                    "UPDATE staged_uploads SET status = 'saved', updated_at = ? WHERE staging_id = ?",
                    (ts, staging_id),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                _safe_unlink(target_path)
                raise

            _safe_unlink(staged_path)
            row = conn.execute("SELECT * FROM vault_documents WHERE doc_id = ?", (doc_id,)).fetchone()
            return dict(row)

    def get_document(self, doc_id: str) -> dict[str, Any] | None:
        did = str(doc_id or "").strip()
        if not did:
            return None
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute("SELECT * FROM vault_documents WHERE doc_id = ?", (did,)).fetchone()
            return dict(row) if row is not None else None

    def list_documents(self, *, include_deleted: bool = True) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_raise()
            if include_deleted:
                rows = conn.execute(
                    "SELECT * FROM vault_documents ORDER BY updated_at DESC, doc_id DESC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM vault_documents WHERE deleted = 0 ORDER BY updated_at DESC, doc_id DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    def read_document_bytes_verified(self, doc_id: str) -> tuple[dict[str, Any], bytes]:
        row = self.get_document(doc_id)
        if row is None:
            raise KeyError(f"doc not found: {doc_id}")
        path = self.vault_dir / str(row["stored_name"])
        data = path.read_bytes()
        if compute_sha256(data) != str(row["sha256"]):
            raise OSError("vault file checksum mismatch")
        return row, data

    def verify_document_file_sha(self, doc_id: str) -> bool:
        row = self.get_document(doc_id)
        if row is None:
            return False
        path = self.vault_dir / str(row["stored_name"])
        if not path.is_file():
            return False
        try:
            return compute_file_sha256(path) == str(row["sha256"])
        except OSError:
            return False

    def set_deleted(self, doc_id: str, deleted: bool) -> dict[str, Any] | None:
        ts = self._now_ts()
        with self._lock:
            conn = self._conn_or_raise()
            cur = conn.execute(
                """
                UPDATE vault_documents
                SET deleted = ?, deleted_at = ?, updated_at = ?
                WHERE doc_id = ?
                """,
                (1 if deleted else 0, ts if deleted else None, ts, doc_id),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return None
            conn.commit()
            row = conn.execute("SELECT * FROM vault_documents WHERE doc_id = ?", (doc_id,)).fetchone()
            return dict(row) if row is not None else None

    def update_document(
        self,
        doc_id: str,
        *,
        title: str | None = None,
        safe_label: str | None = None,
        tags: list[str] | None = None,
        visibility: str | None = None,
        sensitive: bool | None = None,
    ) -> dict[str, Any] | None:
        ts = self._now_ts()
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [ts]
        if title is not None:
            sets.append("title = ?")
            params.append(title)
        if safe_label is not None:
            sets.append("safe_label = ?")
            params.append(safe_label)
        if tags is not None:
            sets.append("tags_json = ?")
            params.append(json.dumps(tags, ensure_ascii=False))
        if visibility is not None:
            sets.append("visibility = ?")
            params.append(visibility)
        if sensitive is not None:
            sets.append("sensitive = ?")
            params.append(1 if sensitive else 0)
        params.append(doc_id)
        with self._lock:
            conn = self._conn_or_raise()
            cur = conn.execute(
                f"UPDATE vault_documents SET {', '.join(sets)} WHERE doc_id = ?",
                tuple(params),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return None
            conn.commit()
            row = conn.execute("SELECT * FROM vault_documents WHERE doc_id = ?", (doc_id,)).fetchone()
            return dict(row) if row is not None else None

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> VaultStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class VaultService:
    """Business logic and real LiveBackend handlers for family files over WhatsApp."""

    def __init__(
        self,
        *,
        store: VaultStore,
        backend: LiveBackend | None = None,
        waha_client: Any = None,
        message_store: Any = None,
        person_registry: Any = None,
        scanner: VirusScanner | None = None,
        ocr_engine: OcrEngine | None = None,
        embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
        max_bytes: int = DEFAULT_MAX_FILE_BYTES,
    ) -> None:
        self.store = store
        self.backend = backend
        self.waha_client = waha_client
        self.message_store = message_store
        self.person_registry = person_registry
        self.scanner = scanner
        self.ocr_engine: OcrEngine = ocr_engine if ocr_engine is not None else RapidOcrEngine()
        self.max_bytes = int(max_bytes)
        self.embed_fn = embed_fn
        self.consent: Any = None  # set when the owner of a private paper can be asked
        self._vectors: dict[tuple[str, float], list[float]] = {}
        self._last_outbox_by_doc: dict[str, int] = {}
        self._lock = threading.Lock()

    def _caller_record(self) -> Any:
        if self.backend is None or self.person_registry is None:
            return None
        caller = str(self.backend.caller or "").strip()
        if not caller:
            return None
        return self.person_registry.find_person(caller)

    def _resolve_person(self, person_ref: str) -> Any:
        if self.person_registry is None:
            return None
        return self.person_registry.find_person(person_ref)

    def _owner_name(self, row: dict[str, Any]) -> str:
        owner = self._resolve_person(str(row["owner_person_id"]))
        return owner.canonical_name if owner is not None else str(row["owner_name"])

    def _format_staged_entry(self, row: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "staging_id": str(row["staging_id"]),
            "filename": str(row["original_filename"] or f"{row['staging_id']}{_ext_for_kind(str(row['file_kind']))}"),
            "kind": str(row["file_kind"]),
            "when": _epoch_to_when(float(row["created_at"]), now_dt),
            "locked_pdf": bool(row["locked_pdf"]),
            "is_identity_doc": bool(row["is_identity_doc"]),
        }
        expiry_iso = str(row.get("detected_expiry_iso") or "").strip()
        if expiry_iso:
            entry["expiry_when"] = spoken_date_zh(expiry_iso)
        if row.get("suggested_label"):
            entry["suggested_label"] = str(row["suggested_label"])
        preview = str(row.get("extracted_text") or "").strip()[:_CONTENTS_SHOWN]
        if preview:
            entry["text_preview"] = preview
        return entry

    def visible_staged_uploads(self) -> list[dict[str, Any]]:
        person = self._caller_record()
        if person is None:
            return []
        now_dt = self.store.now()
        rows = self.store.list_active_staged(person.person_id)
        return [self._format_staged_entry(r, now_dt) for r in rows]

    def stage_incoming_file(
        self,
        *,
        data: bytes,
        owner_person_id: str,
        owner_name: str,
        chat_id: str,
        chat_type: str,
        original_filename: str = "",
        pending_caption: str = "",
    ) -> StageOutcome:
        check = check_incoming_file(data, scanner=self.scanner, max_bytes=self.max_bytes)
        if not check.ok or check.file_type is None:
            return StageOutcome(
                ok=False,
                reason=check.reason,
                user_message=check.user_message,
                filename=original_filename,
            )

        extracted = extract_content(
            data,
            check.file_type,
            filename=original_filename,
            ocr_engine=self.ocr_engine,
        )
        expiry_iso = extracted.expiry_dates[0] if extracted.expiry_dates else ""
        expiry_when = spoken_date_zh(expiry_iso) if expiry_iso else ""
        try:
            row = self.store.create_staged_upload(
                owner_person_id=owner_person_id,
                owner_name=owner_name,
                chat_id=chat_id,
                chat_type=chat_type,
                original_filename=original_filename,
                file_type=check.file_type,
                data=data,
                sha256=check.sha256,
                extracted_text=extracted.text,
                locked_pdf=extracted.locked_pdf,
                ocr_used=extracted.ocr_used,
                is_identity_doc=extracted.is_identity_doc,
                suggested_label=extracted.suggested_label,
                detected_expiry_iso=expiry_iso,
                pending_caption=pending_caption,
            )
        except OSError as exc:
            logger.warning("Failed to stage incoming file: %s", type(exc).__name__)
            return StageOutcome(
                ok=False,
                reason="disk_error",
                user_message=_disk_error_message(exc),
                filename=original_filename,
            )

        staging_id = str(row["staging_id"])
        if extracted.locked_pdf:
            msg = (
                "我收到这份加密的文件了。如果您想让我帮您认出里面的文字方便以后查找，"
                "请直接把密码发给我（我只会用来解锁这一次，不会记住或保存密码）；"
                "如果不用解锁，也可以直接告诉我存成什么名字。"
            )
            return StageOutcome(
                ok=True,
                reason="locked_pdf",
                user_message=msg,
                staging_id=staging_id,
                locked_pdf=True,
                is_identity_doc=extracted.is_identity_doc,
                suggested_label=extracted.suggested_label,
                filename=original_filename,
            )

        is_image = check.file_type.kind != "pdf"
        kind_zh = "图片" if is_image else "文件"
        prompt_parts = [f"我收到这份{kind_zh}了，要不要帮您存下来？名字您可以自己定，不说我就看内容取一个。"]
        if extracted.is_identity_doc:
            prompt_parts.append("这看起来像是个人证件，默认会为您设为私密，不让其他家人看到。")
        if expiry_when:
            prompt_parts.append(f"我在里面看到一个到期日（{expiry_when}），需要我帮您记下提醒吗？")
        return StageOutcome(
            ok=True,
            reason="staged",
            user_message="".join(prompt_parts),
            staging_id=staging_id,
            locked_pdf=False,
            is_identity_doc=extracted.is_identity_doc,
            suggested_label=extracted.suggested_label,
            expiry_iso=expiry_iso,
            expiry_when=expiry_when,
            filename=original_filename,
            ocr_used=extracted.ocr_used,
            beginning=_beginning(extracted),
            is_image=is_image,
        )

    def has_locked_staged(self, owner_person_id: str) -> bool:
        return self.store.get_latest_locked_staged(owner_person_id) is not None

    def try_unlock_locked_staged(self, owner_person_id: str, message_text: str) -> UnlockOutcome:
        """Try unlocking the caller's latest locked staged PDF once; NEVER store or log password."""
        locked = self.store.get_latest_locked_staged(owner_person_id)
        if locked is None:
            return UnlockOutcome(attempted=False, unlocked=False)

        cands, explicit_cue = _extract_password_candidates(message_text)
        if not cands or not _looks_like_password_attempt(message_text, explicit_cue):
            return UnlockOutcome(attempted=False, unlocked=False)

        staging_id = str(locked["staging_id"])
        file_path = self.store.staging_dir / str(locked["stored_name"])
        if not file_path.is_file():
            return UnlockOutcome(attempted=False, unlocked=False)

        try:
            data = file_path.read_bytes()
        except OSError:
            return UnlockOutcome(
                attempted=True,
                unlocked=False,
                staging_id=staging_id,
                user_message="刚才读取那份暂存文件时出错了，没法解锁。",
            )

        ft = FileTypeInfo(
            kind=str(locked["file_kind"]),
            mime_type=str(locked["mime_type"]),
            ext=_ext_for_kind(str(locked["file_kind"])),
        )
        orig_name = str(locked.get("original_filename") or "")

        for cand in cands:
            res = extract_content(
                data,
                ft,
                filename=orig_name,
                password=cand,
                ocr_engine=self.ocr_engine,
            )
            if not res.locked_pdf:
                expiry_iso = res.expiry_dates[0] if res.expiry_dates else ""
                expiry_when = spoken_date_zh(expiry_iso) if expiry_iso else ""
                self.store.update_staged_extracted(
                    staging_id=staging_id,
                    extracted_text=res.text,
                    ocr_used=res.ocr_used,
                    is_identity_doc=res.is_identity_doc,
                    suggested_label=res.suggested_label,
                    detected_expiry_iso=expiry_iso,
                )
                parts = ["已经用您给的密码解锁并读出文字了（密码没有保存）。"]
                pending_cap = str(locked.get("pending_caption") or "").strip()
                if not pending_cap:
                    parts.append("要不要帮您存下来？名字您可以自己定，不说我就看内容取一个。")
                if res.is_identity_doc:
                    parts.append("这看起来像是个人证件，默认会设为私密。")
                if expiry_when:
                    parts.append(f"里面看到一个到期日（{expiry_when}），需要我帮您记下提醒吗？")
                return UnlockOutcome(
                    attempted=True,
                    unlocked=True,
                    staging_id=staging_id,
                    pending_caption=pending_cap,
                    filename=orig_name,
                    is_identity_doc=res.is_identity_doc,
                    expiry_iso=expiry_iso,
                    expiry_when=expiry_when,
                    user_message="".join(parts),
                    beginning=_beginning(res),
                )
            if "decrypt_error" in res.warnings:
                return UnlockOutcome(
                    attempted=True,
                    unlocked=False,
                    staging_id=staging_id,
                    user_message="这份加密文件当前环境解不开，密码没有保存，您可以直接告诉我存成什么名字。",
                )

        return UnlockOutcome(
            attempted=True,
            unlocked=False,
            wrong_password=True,
            staging_id=staging_id,
            user_message="密码不对，没能解开这份文件（刚才发的密码没有保存）。请再试一次，或者直接告诉我存成什么名字。",
        )

    # --- Tool Handlers ---

    def _format_doc_entry(self, row: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        is_sensitive = bool(row["sensitive"])
        entry: dict[str, Any] = {
            "doc_id": str(row["doc_id"]),
            "title": "[SENSITIVE]" if is_sensitive else str(row["title"]),
            "label": str(row["safe_label"]),
            "owner": self._owner_name(row),
            "visibility": str(row["visibility"]),
            "tags": json.loads(str(row["tags_json"] or "[]")),
            "when": _epoch_to_when(float(row["updated_at"]), now_dt),
        }
        return entry

    def _format_manage_doc(self, row: dict[str, Any], now_dt: datetime) -> dict[str, Any]:
        is_sensitive = bool(row["sensitive"])
        return {
            "doc_id": str(row["doc_id"]),
            "title": "[SENSITIVE]" if is_sensitive else str(row["title"]),
            "label": str(row["safe_label"]),
            "owner": self._owner_name(row),
            "visibility": str(row["visibility"]),
            "tags": json.loads(str(row["tags_json"] or "[]")),
            "deleted": bool(row["deleted"]),
            "when": _epoch_to_when(float(row["updated_at"]), now_dt),
        }

    def tool_vault_find(self, args: dict[str, Any]) -> dict[str, Any]:
        person = self._caller_record()
        if person is None:
            return {"ok": False, "status": "no_permission", "error": "暂时无法确认您的身份，没法查找文件。"}

        query = str(args.get("query") or "").strip()
        limit = max(1, min(int(args.get("limit") or 10), 20)) if query else None  # everything means everything
        chat_type = str(self.backend.chat_type if self.backend is not None else "dm")
        now_dt = self.store.now()

        query_terms = [query]
        if query and self.person_registry is not None:
            try:
                expanded = self.person_registry.expand_query_for_caller(person.canonical_name, query)
                if expanded:
                    query_terms = expanded
            except Exception:
                pass

        all_rows = self.store.list_documents(include_deleted=True)
        scored_active: list[tuple[float, dict[str, Any]]] = []
        scored_deleted: list[tuple[float, dict[str, Any]]] = []
        scored_others_private: list[tuple[float, dict[str, Any]]] = []
        semantic_pool: list[tuple[dict[str, Any], str]] = []
        in_full = False

        for row in all_rows:
            is_private = str(row["visibility"]) == "private"
            is_owner = str(row["owner_person_id"]) == person.person_id
            is_deleted = bool(row["deleted"])

            if is_private and not is_owner:
                if chat_type != "dm" or is_deleted:
                    continue
            if is_deleted and not self._can_manage_row(person, row):
                continue

            if not query:  # no name given: everything this person can open
                if not is_deleted and (is_owner or not is_private):
                    scored_active.append((float(row["updated_at"]), self._format_doc_entry(row, now_dt)))
                continue

            tags_list = json.loads(str(row["tags_json"] or "[]"))
            hay = " ".join(
                [
                    str(row["title"]),
                    str(row["safe_label"]),
                    self._owner_name(row),
                    " ".join(tags_list),
                    str(row["extracted_text"]),
                ]
            )
            best_score = max(_match_score(qt, hay) for qt in query_terms)
            has_words = best_score > 0 and _contains(query.lower(), hay.lower())
            in_full = in_full or (has_words and not is_deleted)
            if best_score > 0:
                if is_private and not is_owner:
                    scored_others_private.append(
                        (
                            best_score,
                            {
                                "doc_id": str(row["doc_id"]),
                                "owner": self._owner_name(row),
                                "label": str(row["safe_label"]),
                            },
                        )
                    )
                elif is_deleted:
                    scored_deleted.append((best_score, {**self._format_doc_entry(row, now_dt), "has_words": has_words}))
                else:
                    scored_active.append((best_score, {**self._format_doc_entry(row, now_dt), "has_words": has_words}))
            elif not is_deleted and (is_owner or not is_private):
                semantic_pool.append((row, f"{row['title']} {row['extracted_text']}"[:_CONTENTS_SHOWN]))

        scored_active.sort(key=lambda pair: pair[0], reverse=True)
        scored_deleted.sort(key=lambda pair: pair[0], reverse=True)
        scored_others_private.sort(key=lambda pair: pair[0], reverse=True)

        res: dict[str, Any] = {
            "ok": True,
            "documents": [item for _, item in scored_active[:limit]],
        }
        if not (in_full or scored_others_private):
            res["maybe"] = [self._format_doc_entry(row, now_dt) for row in self._close_in_meaning(query, semantic_pool)]
            res["total"] = len(scored_active) + len(semantic_pool)
            for doc in res["maybe"]:
                self._add_contents(doc, chat_type, _CONTENTS_SHOWN // 3)
        if scored_deleted:
            res["deleted"] = [item for _, item in scored_deleted[:limit]]
        if scored_others_private:
            res["others_private"] = [item for _, item in scored_others_private[:limit]]
        return res

    def warm_up(self) -> None:
        """Read every document for its meaning once, so the first such question after a start is not the slow one."""
        rows = self.store.list_documents(include_deleted=False)
        started = time.monotonic()
        self._close_in_meaning("文件", [(row, f"{row['title']} {row['extracted_text']}"[:_CONTENTS_SHOWN]) for row in rows])
        logger.info("Read %d of %d documents for their meaning in %.1fs", len(self._vectors), len(rows), time.monotonic() - started)

    def _close_in_meaning(self, query: str, pool: list[tuple[dict[str, Any], str]], keep: int = 3) -> list[dict[str, Any]]:
        """Documents that mean what was asked without containing its words, such as an English paper asked for in Chinese."""
        if self.embed_fn is None or not pool or not query:
            return []
        keys = [(str(row["doc_id"]), float(row["updated_at"])) for row, _ in pool]
        new = [(key, text) for key, (_, text) in zip(keys, pool) if key not in self._vectors]
        try:
            asked, *vectors = self.embed_fn([_MEANING_QUESTION + query, *(text for _, text in new)])
        except Exception as exc:
            logger.warning("Search by meaning failed: %s", type(exc).__name__)
            return []
        self._vectors.update(zip((key for key, _ in new), vectors))
        scored = sorted(((_cosine(asked, self._vectors[key]), i) for i, key in enumerate(keys)), reverse=True)
        return [pool[i][0] for _, i in scored[:keep]]

    def choices(self, message: str) -> dict[str, dict[str, Any]]:
        """Name -> entry of the documents this person can open, for the model to choose from."""
        person = self._caller_record()
        if person is None:
            return {}
        in_group = str(self.backend.chat_type if self.backend is not None else "dm") != "dm"
        rows, others = [], []
        for row in self.store.list_documents(include_deleted=True):
            if row["visibility"] == "private" and str(row["owner_person_id"]) != person.person_id:
                # Its name only, so that it can be asked for; the owner decides whether it is sent.
                if self.consent is not None and not in_group and not row["deleted"]:
                    others.append(row)
                continue
            if row["deleted"] and (in_group and row["visibility"] == "private" or not self._can_manage_row(person, row)):
                continue
            rows.append(row)
        if len(rows) > _MOST_CHOICES and self.embed_fn is not None:
            pool = [(row, f"{row['title']} {row['extracted_text']}"[:_CONTENTS_SHOWN]) for row in rows]
            rows = self._close_in_meaning(message, pool, _MOST_CHOICES) or rows
        found: dict[str, dict[str, Any]] = {}
        for row in sorted(rows, key=lambda r: str(r["safe_label"] if r["sensitive"] else r["title"])):
            name = str(row["safe_label"] if row["sensitive"] else row["title"]) + ("（已删除）" if row["deleted"] else "")
            name = f"{name}（{row['doc_id']}）" if name in found else name
            found[name] = self._format_manage_doc(row, self.store.now())
        if others:  # beside somebody else's 护照, the speaker's own has to say that it is
            mine = {r["doc_id"] for r in rows if str(r["owner_person_id"]) == person.person_id}
            found = {f"{name}（对方自己的）" if d["doc_id"] in mine else name: d for name, d in found.items()}
        for row in others:
            owner, label = self._owner_name(row), str(row["safe_label"] if row["sensitive"] else row["title"])
            found[f"{owner}的{label.removeprefix(owner + '的')}（要{owner}同意才发）"] = {
                "doc_id": str(row["doc_id"]), "title": label, "label": label, "visibility": "private",
                "tags": [], "owner": owner, "deleted": False,
            }
        return found

    def show_contents(self, docs: list[dict[str, Any]]) -> None:
        """Called once the search is narrowed to the right person, since five passports are one per person."""
        for doc in docs:
            self._add_contents(doc, str(self.backend.chat_type if self.backend is not None else "dm"), _CONTENTS_SHOWN // len(docs))

    def _add_contents(self, entry: dict[str, Any], chat_type: str, shown: int = _CONTENTS_SHOWN) -> None:
        """What the document says, so a question about it can be answered; personal papers show only the expiry date."""
        row = self.store.get_document(entry["doc_id"])
        me = self._caller_record()
        others = me is None or row is not None and str(row["owner_person_id"]) != me.person_id
        if row is None:
            return
        if row["visibility"] == "private" and (chat_type != "dm" or others):
            # Told nothing, the model said that somebody's passport was still valid.
            owner = self._owner_name(row)
            why = f"看不到里面，这是{owner}的私人文件；对方要这一份就 send，会先问{owner}" if others else "私人文件，不在群里说"
            entry["expiry_when"] = entry["contents"] = why
            return
        text = " ".join(str(row["extracted_text"]).split())
        entry["expiry_when"] = "、".join(spoken_date_zh(day) for day in detect_expiry_dates(text)) or "没有写"
        if not row["sensitive"]:
            entry["contents"] = text[:shown] + ("……（后面还有）" if len(text) > shown else "")

    def tool_vault_save(self, args: dict[str, Any]) -> dict[str, Any]:
        person = self._caller_record()
        if person is None:
            return {"ok": False, "status": "no_permission", "error": "暂时无法确认您的身份，没法保存文件。"}

        staging_id = str(args.get("staging_id") or "").strip()
        if not staging_id:
            return {"ok": False, "status": "failed", "error": "没有找到要保存的文件编号。"}

        staged = self.store.get_staged(staging_id, owner_person_id=person.person_id)
        if staged is None or staged.get("status") != "staged":
            return {"ok": False, "status": "not_found", "error": "没有找到这份暂存文件，可能已经保存过或超过二十四小时被清理了。"}

        raw_title = str(args.get("title") or "").strip()
        orig_name = str(staged.get("original_filename") or "").strip()
        title = raw_title or orig_name or f"{staged['file_kind']}_{staging_id}"
        tags = _parse_tags(args.get("tags"))

        is_id, id_label = detect_identity_document(
            filename=orig_name,
            title=title,
            tags=" ".join(tags),
            text=str(staged.get("extracted_text") or ""),
        )
        is_identity = bool(staged.get("is_identity_doc")) or is_id
        if "private" in args and isinstance(args["private"], bool):
            is_private = args["private"]
        else:
            is_private = is_identity

        visibility = "private" if is_private else "shared"
        sensitive = is_identity
        about = self.person_registry.person_named_in(title) or person  # a son may store his father's passport
        safe_label = f"{about.canonical_name}的{id_label}" if (is_identity and id_label) else title

        try:
            saved = self.store.save_from_staged(
                staging_id=staging_id,
                owner_person_id=person.person_id,
                title=title,
                safe_label=safe_label,
                visibility=visibility,
                sensitive=sensitive,
                tags=tags,
            )
        except KeyError:
            return {"ok": False, "status": "not_found", "error": "没有找到这份暂存文件，可能已经保存过或过期了。"}
        except FileNotFoundError:
            return {"ok": False, "status": "failed", "error": "暂存文件已经不在硬盘上了，请重新发给我。"}
        except OSError as exc:
            logger.warning("Failed to save vault file %s: %s", staging_id, exc)
            return {"ok": False, "status": "failed", "error": _disk_error_message(exc)}

        now_dt = self.store.now()
        out: dict[str, Any] = {
            "ok": True,
            "doc_id": str(saved["doc_id"]),
            "staging_id": staging_id,
            "title": "[SENSITIVE]" if sensitive else str(saved["title"]),
            "label": str(saved["safe_label"]),
            "visibility": visibility,
            "tags": tags,
            "when": _epoch_to_when(float(saved["created_at"]), now_dt),
            "workflow_complete": True,
        }
        expiry_iso = str(staged.get("detected_expiry_iso") or "").strip()
        if expiry_iso:
            expiry_when = spoken_date_zh(expiry_iso)
            out["expiry_when"] = expiry_when
            out["expiry_question"] = f"我在文件里看到一个到期日（{expiry_when}），需要我帮您记下提醒吗？"
        return out

    def readback_vault_save(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        person = self._caller_record()
        if person is None:
            return False
        doc_id = str(result.get("doc_id") or "").strip()
        if not doc_id:
            return False
        row = self.store.get_document(doc_id)
        if row is None or str(row["owner_person_id"]) != person.person_id or bool(row["deleted"]):
            return False
        return self.store.verify_document_file_sha(doc_id)

    def _caller_dm_chat_id(self, person: Any) -> str:
        jids = list(getattr(person, "wa_jids", ()) or ())
        for jid in jids:
            if str(jid).lower().endswith("@c.us"):
                return str(jid)
        return str(jids[0]) if jids else ""

    def tool_vault_send(self, args: dict[str, Any]) -> dict[str, Any]:
        person = self._caller_record()
        if person is None:
            return {"ok": False, "status": "no_permission", "error": "暂时无法确认您的身份，没法发送文件。"}

        doc_id = str(args.get("doc_id") or "").strip()
        to = str(args.get("to") or "dm").strip()
        row = self.store.get_document(doc_id)
        if row is None or bool(row["deleted"]):
            return {"ok": False, "status": "not_found", "error": "没有找到这份文件，或者它已经被删掉了。"}

        is_private = str(row["visibility"]) == "private"
        is_owner = str(row["owner_person_id"]) == person.person_id
        chat_type = str(self.backend.chat_type if self.backend is not None else "dm")
        cur_chat_id = str(self.backend.chat_id if self.backend is not None else "").strip()

        if is_private and not is_owner:
            if self.consent is not None:
                return self.consent.ask(person, row)
            return {
                "ok": False,
                "status": "not_available",
                "error": "这是其他家人的私密文件，目前还不支持代为向对方申请发送。",
            }

        if is_private and chat_type == "group" and to == "here":
            return {
                "ok": False,
                "status": "no_permission",
                "error": "私密文件不能发到群里。如果您需要，我可以单独私聊发给您，您也可以直接私聊我来取。",
            }

        if to == "here":
            target_chat_id = cur_chat_id
        elif chat_type == "dm":
            target_chat_id = cur_chat_id or self._caller_dm_chat_id(person)
        else:
            target_chat_id = self._caller_dm_chat_id(person)

        if not target_chat_id:
            return {"ok": False, "status": "failed", "error": "找不到您的私聊账号，没法私聊发送这份文件。"}

        return self._send_bytes(doc_id, target_chat_id, to)

    def send_approved(self, doc_id: str, chat_id: str) -> dict[str, Any]:
        """To the private chat of somebody the owner of the paper has just said yes to."""
        row = self.store.get_document(doc_id)
        if row is None or bool(row["deleted"]):
            return {"ok": False, "status": "not_found", "error": "这份文件已经删掉了，没有发出去。"}
        if not chat_id or chat_id.endswith("@g.us"):
            return {"ok": False, "status": "failed", "error": "找不到对方的私聊账号，没有发出去。"}
        return self._send_bytes(doc_id, chat_id, "dm")

    def _send_bytes(self, doc_id: str, target_chat_id: str, to: str) -> dict[str, Any]:
        if self.waha_client is None:
            return {"ok": False, "status": "not_available", "error": "文件发送通道还没有准备好，暂时发不了。"}

        try:
            row, data = self.store.read_document_bytes_verified(doc_id)
        except OSError as exc:
            logger.warning("Failed to read vault file %s before send: %s", doc_id, exc)
            return {"ok": False, "status": "failed", "error": "读取这份文件时出错了，没法发出去。"}

        display_name = str(row["safe_label"] if row["sensitive"] else row["title"])
        ext = _ext_for_kind(str(row["file_kind"]))
        send_filename = display_name if display_name.lower().endswith(ext) else f"{display_name}{ext}"
        mime_type = str(row["mime_type"] or _mime_for_kind(str(row["file_kind"])))

        outbox_id: int | None = None
        if self.message_store is not None:
            try:
                outbox_id = self.message_store.begin_outbox(target_chat_id, f"[文件] {display_name}", inbox_seq=None)
            except Exception:
                logger.exception("Failed to create outbox row for vault_send %s", doc_id)

        try:
            resp = self.waha_client.send_file(
                target_chat_id,
                data,
                filename=send_filename,
                mimetype=mime_type,
                caption=display_name,
            )
        except Exception as exc:
            is_timeout = _is_timeout_exc(exc)
            out_status = "unconfirmed" if is_timeout else "failed"
            logger.warning("vault_send %s (%s) to %s: %s", doc_id, out_status, target_chat_id, exc)
            if self.message_store is not None and outbox_id is not None:
                try:
                    self.message_store.finish_outbox(outbox_id, out_status, error_detail=str(exc))
                except Exception:
                    logger.exception("Failed to finish outbox %s", outbox_id)
            if is_timeout:
                return {
                    "ok": False,
                    "status": "unconfirmed",
                    "error": "文件发送请求超时了，不确定有没有真的发出去，我没有重复发送，请您先检查一下聊天记录。",
                }
            return {"ok": False, "status": "failed", "error": "文件没能发出去，请稍后再试。"}

        wa_msg_id = _extract_wa_msg_id(resp)
        if not wa_msg_id:
            if self.message_store is not None and outbox_id is not None:
                try:
                    self.message_store.finish_outbox(outbox_id, "unconfirmed", error_detail="missing wa_msg_id")
                except Exception:
                    logger.exception("Failed to finish outbox %s", outbox_id)
            return {
                "ok": False,
                "status": "unconfirmed",
                "error": "文件已发出，但没拿到发送成功回执，不确定您有没有收到，我没有重复发送。",
            }

        if self.message_store is not None and outbox_id is not None:
            try:
                self.message_store.finish_outbox(outbox_id, "sent", wa_msg_id=wa_msg_id)
            except Exception:
                logger.exception("Failed to mark outbox %s as sent", outbox_id)
        with self._lock:
            if outbox_id is not None:
                self._last_outbox_by_doc[doc_id] = outbox_id

        now_dt = self.store.now()
        return {
            "ok": True,
            "doc_id": doc_id,
            "to": to,
            "status": "sent",
            "title": "[SENSITIVE]" if row["sensitive"] else str(row["title"]),
            "label": str(row["safe_label"]),
            "wa_msg_id": wa_msg_id,
            "when": spoken_when(now_dt, now_dt),
            "workflow_complete": True,
        }

    def readback_vault_send(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        if result.get("status") != "sent":
            return False
        wa_msg_id = str(result.get("wa_msg_id") or "").strip()
        if not wa_msg_id:
            return False
        doc_id = str(result.get("doc_id") or args.get("doc_id") or "").strip()
        if self.message_store is not None and hasattr(self.message_store, "get_outbox"):
            with self._lock:
                outbox_id = self._last_outbox_by_doc.get(doc_id)
            if outbox_id is None:
                return False
            ob = self.message_store.get_outbox(outbox_id)
            return bool(ob is not None and ob.get("status") == "sent" and ob.get("wa_msg_id") == wa_msg_id)
        return True

    def _can_manage_row(self, person: Any, row: dict[str, Any]) -> bool:
        is_owner = str(row["owner_person_id"]) == person.person_id
        if str(row["visibility"]) == "private":
            return is_owner
        return is_owner or str(person.role) == "owner"

    def tool_vault_manage(self, args: dict[str, Any]) -> dict[str, Any]:
        person = self._caller_record()
        if person is None:
            return {"ok": False, "status": "no_permission", "error": "暂时无法确认您的身份，没法修改文件。"}

        action = str(args.get("action") or "").strip()
        doc_id = str(args.get("doc_id") or "").strip()
        row = self.store.get_document(doc_id)
        if row is None:
            return {"ok": False, "status": "not_found", "error": "没有找到这份文件。"}

        if not self._can_manage_row(person, row):
            if str(row["visibility"]) == "private":
                return {"ok": False, "status": "no_permission", "error": "只有这份私密文件的主人才能修改或删除。"}
            return {"ok": False, "status": "no_permission", "error": "只有保存这份共享文件的人或房主才能修改或删除。"}

        now_dt = self.store.now()
        if action == "delete":
            updated = self.store.set_deleted(doc_id, True)
            if updated is None:
                return {"ok": False, "status": "failed", "error": "删除文件失败，请稍后再试。"}
            return {
                "ok": True,
                "action": "delete",
                "doc_id": doc_id,
                "document": self._format_manage_doc(updated, now_dt),
                "when": _epoch_to_when(float(updated["updated_at"]), now_dt),
                "workflow_complete": True,
            }

        if action == "restore":
            updated = self.store.set_deleted(doc_id, False)
            if updated is None:
                return {"ok": False, "status": "failed", "error": "恢复文件失败，请稍后再试。"}
            return {
                "ok": True,
                "action": "restore",
                "doc_id": doc_id,
                "document": self._format_manage_doc(updated, now_dt),
                "when": _epoch_to_when(float(updated["updated_at"]), now_dt),
                "workflow_complete": True,
            }

        if action == "update":
            if bool(row["deleted"]):
                return {"ok": False, "status": "failed", "error": "这份文件已经删除了，请先恢复再修改。"}
            new_title: str | None = None
            new_label: str | None = None
            new_tags: list[str] | None = None
            new_vis: str | None = None
            if "title" in args:
                t = str(args["title"] or "").strip()
                if not t:
                    return {"ok": False, "status": "failed", "error": "文件标题不能为空。"}
                new_title = t
                if not bool(row["sensitive"]):
                    new_label = t
            if "tags" in args:
                new_tags = _parse_tags(args["tags"])
            if "visibility" in args:
                v = str(args["visibility"] or "").strip()
                if v not in ("shared", "private"):
                    return {"ok": False, "status": "failed", "error": "可见范围只能是共享或私密。"}
                new_vis = v
            if new_title is None and new_tags is None and new_vis is None:
                return {"ok": False, "status": "failed", "error": "请说明要修改文件的标题、标签还是私密状态。"}
            updated = self.store.update_document(
                doc_id,
                title=new_title,
                safe_label=new_label,
                tags=new_tags,
                visibility=new_vis,
            )
            if updated is None:
                return {"ok": False, "status": "failed", "error": "修改文件失败，请稍后再试。"}
            return {
                "ok": True,
                "action": "update",
                "doc_id": doc_id,
                "document": self._format_manage_doc(updated, now_dt),
                "when": _epoch_to_when(float(updated["updated_at"]), now_dt),
                "workflow_complete": True,
            }

        return {"ok": False, "status": "failed", "error": "不支持这个文件管理操作。"}

    def readback_vault_manage(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        doc_id = str(result.get("doc_id") or args.get("doc_id") or "").strip()
        action = str(args.get("action") or "").strip()
        row = self.store.get_document(doc_id)
        if row is None:
            return False
        if action == "delete":
            return bool(row["deleted"]) is True
        if action == "restore":
            return bool(row["deleted"]) is False
        if action == "update":
            if "title" in args and str(row["title"]) != str(args["title"] or "").strip():
                return False
            if "tags" in args and json.loads(str(row["tags_json"] or "[]")) != _parse_tags(args["tags"]):
                return False
            if "visibility" in args and str(row["visibility"]) != str(args["visibility"] or "").strip():
                return False
            return True
        return False


def register_vault_tools(backend: LiveBackend, service: VaultService) -> VaultService:
    """Register vault_find, vault_save, vault_send, vault_manage on a LiveBackend."""
    service.backend = backend
    backend.register("vault_find", service.tool_vault_find, mutates=False)
    backend.register("vault_save", service.tool_vault_save, mutates=True, readback=service.readback_vault_save)
    backend.register("vault_send", service.tool_vault_send, mutates=True, readback=service.readback_vault_send)
    backend.register("vault_manage", service.tool_vault_manage, mutates=True, readback=service.readback_vault_manage)
    backend.visible_staged_uploads = service.visible_staged_uploads  # type: ignore[method-assign]
    backend.show_file_contents = service.show_contents  # type: ignore[attr-defined]
    backend.file_choices = service.choices  # type: ignore[attr-defined]
    backend.meaning_fn = service.embed_fn  # type: ignore[attr-defined]  # also for long lists and memories
    return service
