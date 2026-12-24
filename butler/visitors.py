"""Messages from people outside the family: shown in the family group, answered by quoting them there.

Help desks work this way inside a team chat: what is written under a customer's message goes to the customer, and
nothing else does. https://www.chatwoot.com/hc/user-guide/articles/1677774874-how-to-answer-conversations-from-slack
The language model never sees any of it, so nothing a stranger writes can make the butler do something.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .identity import PersonRecord
from .reminders import TZ_PLUS8, now_plus8, parse_iso_plus8
from .waha_adapter import Attachment, deliver

# WhatsApp Business greets a customer the first time, and again after 14 days without a message.
GREET_AGAIN_S = 14 * 24 * 3600

_PASSED_ON = (
    "您好，我是这家的智能管家。您的留言已经转给家里人，他们一回复我就告诉您。\n\n"
    "Hi, I'm this home's digital butler. Your message has been passed on to the family. I'll send you their reply.\n\n"
    "Hai, saya pembantu digital rumah ini. Mesej anda sudah disampaikan kepada keluarga. Jawapan mereka akan saya hantar di sini."
)
_NOT_PASSED_ON = (
    "您的留言刚才没能转出去，劳您过一会儿再发一次。\n\n"
    "Sorry, your message could not be passed on. Please send it again in a while.\n\n"
    "Maaf, mesej anda tidak dapat disampaikan. Sila hantar sekali lagi sebentar nanti."
)


@dataclass(frozen=True)
class Visitor:
    number: int
    chat_id: str
    name: str
    phone: str
    last_seen: float
    blocked: bool

    @property
    def short(self) -> str:
        return f"{self.number} 号 {self.name}".strip()

    @property
    def label(self) -> str:
        return f"{self.name}（{self.phone}）" if self.name and self.phone else self.name or self.phone or "没有显示名字的人"


class VisitorStore:
    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS visitors (
                    number INTEGER PRIMARY KEY AUTOINCREMENT,
                    wa_id TEXT NOT NULL UNIQUE,
                    chat_id TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    last_seen REAL NOT NULL DEFAULT 0,
                    blocked_at REAL
                );
                CREATE TABLE IF NOT EXISTS visitor_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    number INTEGER NOT NULL REFERENCES visitors(number),
                    answered_by TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL,
                    wa_msg_id TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_visitor_messages_wa ON visitor_messages(wa_msg_id);
                """
            )

    @staticmethod
    def _visitor(row: sqlite3.Row | None) -> Visitor | None:
        if row is None:
            return None
        phone = f"+{row['wa_id'].partition('@')[0]}" if row["wa_id"].endswith("@c.us") else ""
        return Visitor(row["number"], row["chat_id"], row["name"], phone, row["last_seen"], row["blocked_at"] is not None)

    def meet(self, wa_id: str, chat_id: str, name: str) -> Visitor:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO visitors (wa_id, chat_id, name) VALUES (?, ?, ?) ON CONFLICT(wa_id) DO UPDATE"
                " SET chat_id = excluded.chat_id, name = CASE WHEN excluded.name = '' THEN name ELSE excluded.name END",
                (wa_id, chat_id, name),
            )
            return self._visitor(self._conn.execute("SELECT * FROM visitors WHERE wa_id = ?", (wa_id,)).fetchone())

    def said(self, visitor: Visitor, text: str, notice_id: str) -> None:
        """What they wrote, and the notice in the family group that shows it."""
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute("UPDATE visitors SET last_seen = ? WHERE number = ?", (now, visitor.number))
            self._conn.execute(
                "INSERT INTO visitor_messages (number, text, wa_msg_id, created_at) VALUES (?, ?, ?, ?)",
                (visitor.number, text, notice_id, now),
            )

    def answered(self, visitor: Visitor, person_id: str, text: str, wa_msg_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO visitor_messages (number, answered_by, text, wa_msg_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (visitor.number, person_id, text, wa_msg_id, time.time()),
            )

    def shown_in(self, notice_id: str) -> Visitor | None:
        """Whose message this notice in the family group shows."""
        with self._lock:
            return self._visitor(
                self._conn.execute(
                    "SELECT v.* FROM visitor_messages m JOIN visitors v USING (number)"
                    " WHERE m.wa_msg_id = ? AND m.wa_msg_id <> '' AND m.answered_by = ''",
                    (notice_id,),
                ).fetchone()
            )

    def block(self, visitor: Visitor, blocked: bool) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE visitors SET blocked_at = ? WHERE number = ?", (time.time() if blocked else None, visitor.number)
            )

    def get(self, number: int) -> Visitor | None:
        with self._lock:
            return self._visitor(self._conn.execute("SELECT * FROM visitors WHERE number = ?", (number,)).fetchone())

    def last_answer(self, number: int) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT text FROM visitor_messages WHERE number = ? AND answered_by <> '' ORDER BY id DESC LIMIT 1", (number,)
            ).fetchone()
        return row["text"] if row else ""

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def why_not_let_in(scanner: Any, data: bytes) -> str:
    result = scanner.scan(data) if scanner is not None else None
    if result is None or result.status not in ("clean", "infected"):
        return "没能做安全检查，所以没有转过来。"
    return "可能带有病毒，已经拦下。" if result.status == "infected" else ""


class VisitorDesk:
    def __init__(
        self,
        *,
        store: VisitorStore,
        family_group: Callable[[], str],
        waha_client: Any,
        message_store: Any,
        check_file: Callable[[bytes], str],
        guard_note: Callable[[str], str] | None = None,
    ) -> None:
        """`check_file(data)` says why a stranger's file is not let in; empty when it is fine."""
        self.store = store
        self.family_group = family_group
        self.waha_client = waha_client
        self.message_store = message_store
        self.check_file = check_file
        self.guard_note = guard_note

    def _send(self, chat_id: str, text: str, file: Attachment | None = None, seq: int | None = None) -> tuple[str, str]:
        return deliver(self.waha_client, self.message_store, chat_id, text, file=file, inbox_seq=seq)

    def quoted(self, chat_id: str, message_id: str) -> Visitor | None:
        """The person an answer is for: only a message in the family group that quotes a notice is one."""
        return self.store.shown_in(message_id) if message_id and chat_id == self.family_group() else None

    def arrived(
        self, *, wa_id: str, chat_id: str, name: str, text: str, file: Attachment | None = None, seq: int | None = None
    ) -> None:
        visitor = self.store.meet(wa_id, chat_id, name)
        if visitor.blocked:
            return
        refused = self.check_file(file.data) if file is not None else ""
        if refused:
            text, file = f"{text}\n（还发来一个文件「{file.filename}」。{refused}）".strip(), None
        greet = time.time() - visitor.last_seen > GREET_AGAIN_S
        notice = f"📩 外人留言 {visitor.number} 号\n{visitor.label}：\n{text or '（发来一个文件）'}"
        if greet:
            notice += "\n\n引用这条信息来回复，我就把您的话转给对方。"
        status, notice_id = self._send(self.family_group(), notice, file, seq)
        if status != "sent" or not notice_id:
            self._send(chat_id, _NOT_PASSED_ON, seq=seq)
            return
        self.store.said(visitor, text, notice_id)
        note = self.guard_note(wa_id) if self.guard_note is not None else ""
        if answer := "\n\n".join(part for part in (_PASSED_ON if greet else "", note) if part):
            self._send(chat_id, answer, seq=seq)

    def answer(
        self,
        visitor: Visitor,
        *,
        person_id: str,
        message_id: str,
        text: str,
        file: Attachment | None = None,
        spoken: bool = False,
        seq: int | None = None,
    ) -> None:
        """Pass the family's words on as they are, without saying who in the family wrote them."""
        status, sent_id = self._send(visitor.chat_id, text, file, seq)
        if status != "sent":
            doubt = "没有发出去，请再试一次。" if status == "failed" else "发了，但没能确认对方有没有收到。"
            self._send(self.family_group(), f"给 {visitor.short} 的回复{doubt}", seq=seq)
            return
        self.store.answered(visitor, person_id, text, sent_id)
        if not spoken:
            try:
                self.waha_client.react(message_id, "✅")
                return
            except Exception:  # then it is said in words
                pass
        self._send(self.family_group(), f"已回复 {visitor.short}：\n{text}", seq=seq)

    def handle(self, backend: Any, args: dict[str, Any]) -> dict[str, Any]:
        """What the family asks the butler to do about the visitor they quoted."""
        visitor, action = backend.visitor, args["action"]
        if action != "reply":
            self.store.block(visitor, action == "block")
            return {"ok": True}
        person = backend.person_registry.find_person(backend.caller)
        status, sent_id = self._send(visitor.chat_id, args["words"])
        if status != "sent":
            unsure = status == "unconfirmed"
            return {"ok": False, "error": "发出去了，但没能确认那位外人有没有收到。" if unsure else "没有发出去，请稍后再试。"}
        self.store.answered(visitor, person.person_id, args["words"], sent_id)
        return {"ok": True}

    def readback(self, backend: Any, args: dict[str, Any]) -> bool:
        if args["action"] == "reply":
            return self.store.last_answer(backend.visitor.number) == args["words"]
        return self.store.get(backend.visitor.number).blocked == (args["action"] == "block")


def register_visitor_tool(backend: Any, desk: VisitorDesk) -> None:
    backend.register(
        "visitor_manage",
        lambda args: desk.handle(backend, args),
        mutates=True,
        readback=lambda args, result: desk.readback(backend, args),
    )


_PASS_CREATOR_ROLES = frozenset({"owner", "family"})
_PASS_GUARD_ROLES = frozenset({"security"})
_PASS_DT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?$")
_GUARD_PASS_FIELDS = ("pass_id", "name", "car_plate", "valid_from", "valid_until")


def _norm_plate(raw: Any) -> str:
    return re.sub(r"[\s-]+", "", str(raw or "").strip().upper())


def _clean_plate(raw: Any) -> str:
    return " ".join(str(raw or "").strip().upper().split())


def _parse_pass_dt(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        dt = raw.replace(tzinfo=TZ_PLUS8) if raw.tzinfo is None else raw.astimezone(TZ_PLUS8)
        return dt.replace(microsecond=0)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if _PASS_DT_RE.match(text):
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        return dt.replace(tzinfo=TZ_PLUS8, microsecond=0)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return parse_iso_plus8(text)
    if dt.tzinfo is None:
        return None
    return dt.astimezone(TZ_PLUS8).replace(microsecond=0)


def _resolve_pass_actor(actor: Any, people_store: Any = None) -> tuple[str, str, str]:
    """Return (role, person_id, name) only for a real PersonRecord or known person_id."""
    person: PersonRecord | None = None
    if isinstance(actor, PersonRecord):
        person = actor
    elif isinstance(actor, str):
        pid = actor.strip()
        if pid and people_store is not None and hasattr(people_store, "get_person"):
            person = people_store.get_person(pid)
    if person is None:
        return "stranger", "", ""
    role = str(person.role or "").strip().lower()
    if role in _PASS_CREATOR_ROLES or role in _PASS_GUARD_ROLES:
        return role, str(person.person_id), str(person.canonical_name)
    return "stranger", str(person.person_id), str(person.canonical_name)


@dataclass(frozen=True)
class VisitorPass:
    """Registered guest/delivery pass with plate and validity window."""

    pass_id: str
    name: str
    car_plate: str
    valid_from: str
    valid_until: str
    created_by: str
    created_by_name: str
    created_at: str
    revoked_at: str | None = None
    revoked_by: str | None = None

    @property
    def valid_from_dt(self) -> datetime:
        dt = _parse_pass_dt(self.valid_from)
        assert dt is not None
        return dt

    @property
    def valid_until_dt(self) -> datetime:
        dt = _parse_pass_dt(self.valid_until)
        assert dt is not None
        return dt

    def is_visible_at(self, now: datetime, *, guard: bool = False) -> bool:
        """One visibility rule: active passes until valid_until for family; started..until for guards."""
        if self.revoked_at is not None:
            return False
        current = now.astimezone(TZ_PLUS8)
        if current > self.valid_until_dt:
            return False
        if guard and current < self.valid_from_dt:
            return False
        return True


def _serialize_pass(vp: VisitorPass, *, guard: bool) -> dict[str, Any]:
    data = asdict(vp)
    if guard:
        return {k: data[k] for k in _GUARD_PASS_FIELDS}
    return data


class VisitorPassStore:
    """SQLite persistence for visitor vehicle/entry passes."""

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
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS visitor_passes (
                    pass_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    car_plate TEXT NOT NULL,
                    plate_norm TEXT NOT NULL,
                    valid_from TEXT NOT NULL DEFAULT '',
                    valid_until TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_by_name TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    revoked_at TEXT,
                    revoked_by TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_visitor_passes_valid ON visitor_passes(valid_until, revoked_at);
                CREATE INDEX IF NOT EXISTS idx_visitor_passes_plate ON visitor_passes(plate_norm);
                """
            )
            cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(visitor_passes)").fetchall()}
            if "valid_from" not in cols:
                self._conn.execute("ALTER TABLE visitor_passes ADD COLUMN valid_from TEXT NOT NULL DEFAULT ''")
                self._conn.execute("UPDATE visitor_passes SET valid_from = created_at WHERE valid_from = ''")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_pass(row: sqlite3.Row | None) -> VisitorPass | None:
        if row is None:
            return None
        valid_from = str(row["valid_from"]) if row["valid_from"] else str(row["created_at"])
        return VisitorPass(
            pass_id=str(row["pass_id"]),
            name=str(row["name"]),
            car_plate=str(row["car_plate"]),
            valid_from=valid_from,
            valid_until=str(row["valid_until"]),
            created_by=str(row["created_by"]),
            created_by_name=str(row["created_by_name"]),
            created_at=str(row["created_at"]),
            revoked_at=str(row["revoked_at"]) if row["revoked_at"] is not None else None,
            revoked_by=str(row["revoked_by"]) if row["revoked_by"] is not None else None,
        )

    def issue(
        self,
        name: str,
        valid_until: str | datetime,
        *,
        car_plate: str = "",
        valid_from: str | datetime | None = None,
        created_by: str = "",
        created_by_name: str = "",
        now: datetime | None = None,
    ) -> VisitorPass:
        clean_name = str(name or "").strip()
        clean_plate = _clean_plate(car_plate)
        plate_norm = _norm_plate(car_plate)
        if not clean_name:
            raise ValueError("访客姓名不能为空。")
        current = now.astimezone(TZ_PLUS8) if now is not None else now_plus8(self._now_fn)
        from_dt = current.replace(microsecond=0) if valid_from is None else _parse_pass_dt(valid_from)
        until_dt = _parse_pass_dt(valid_until)
        if from_dt is None or until_dt is None:
            raise ValueError("通行证时间格式不对。")
        if until_dt < current or until_dt < from_dt:
            raise ValueError("通行证有效期时间不合理。")

        pass_id = f"vp_{uuid.uuid4().hex[:10]}"
        from_iso = from_dt.isoformat(timespec="seconds")
        until_iso = until_dt.isoformat(timespec="seconds")
        created_iso = current.replace(microsecond=0).isoformat(timespec="seconds")
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO visitor_passes (
                    pass_id, name, car_plate, plate_norm, valid_from, valid_until,
                    created_by, created_by_name, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pass_id,
                    clean_name,
                    clean_plate,
                    plate_norm,
                    from_iso,
                    until_iso,
                    created_by,
                    created_by_name,
                    created_iso,
                ),
            )
            row = self._conn.execute("SELECT * FROM visitor_passes WHERE pass_id = ?", (pass_id,)).fetchone()
        vp = self._row_to_pass(row)
        assert vp is not None
        return vp

    def update(self, pass_id: str, *, name: str, car_plate: str, valid_from: datetime, valid_until: datetime) -> VisitorPass | None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE visitor_passes SET name = ?, car_plate = ?, plate_norm = ?, valid_from = ?, valid_until = ?"
                " WHERE pass_id = ? AND revoked_at IS NULL",
                (name, _clean_plate(car_plate), _norm_plate(car_plate), valid_from.isoformat(timespec="seconds"),
                 valid_until.isoformat(timespec="seconds"), pass_id),
            )
        return self.get(pass_id)

    def get(self, pass_id: str) -> VisitorPass | None:
        pid = str(pass_id or "").strip()
        if not pid:
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM visitor_passes WHERE pass_id = ?", (pid,)).fetchone()
        return self._row_to_pass(row)

    def revoke(
        self,
        pass_id: str,
        *,
        revoked_by: str = "",
        now: datetime | None = None,
    ) -> VisitorPass | None:
        pid = str(pass_id or "").strip()
        if not pid:
            return None
        current = now.astimezone(TZ_PLUS8) if now is not None else now_plus8(self._now_fn)
        revoked_iso = current.replace(microsecond=0).isoformat(timespec="seconds")
        with self._lock, self._conn:
            existing = self._conn.execute("SELECT * FROM visitor_passes WHERE pass_id = ?", (pid,)).fetchone()
            if existing is None:
                return None
            if existing["revoked_at"] is None:
                self._conn.execute(
                    "UPDATE visitor_passes SET revoked_at = ?, revoked_by = ? WHERE pass_id = ?",
                    (revoked_iso, revoked_by, pid),
                )
            row = self._conn.execute("SELECT * FROM visitor_passes WHERE pass_id = ?", (pid,)).fetchone()
        return self._row_to_pass(row)

    def list_passes(
        self,
        *,
        now: datetime | None = None,
        guard: bool = False,
        car_plate: str | None = None,
    ) -> list[VisitorPass]:
        current = now.astimezone(TZ_PLUS8) if now is not None else now_plus8(self._now_fn)
        target_plate = _norm_plate(car_plate) if car_plate is not None else None
        if target_plate is not None and not target_plate:
            return []
        sql = "SELECT * FROM visitor_passes"
        params: tuple[Any, ...] = ()
        if target_plate is not None:
            sql += " WHERE plate_norm = ?"
            params = (target_plate,)
        sql += " ORDER BY valid_from ASC, valid_until ASC, created_at ASC, pass_id ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        out: list[VisitorPass] = []
        for row in rows:
            vp = self._row_to_pass(row)
            if vp is not None and vp.is_visible_at(current, guard=guard):
                out.append(vp)
        return out


class VisitorPassService:
    """Role-scoped service for issuing, revoking, and checking visitor passes."""

    def __init__(
        self,
        store: VisitorPassStore,
        *,
        people_store: Any = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.people_store = people_store
        self._now_fn = now_fn

    def _now(self) -> datetime:
        return now_plus8(self._now_fn or self.store._now_fn)

    def issue(
        self,
        actor: Any,
        *,
        name: str,
        valid_until: str | datetime,
        car_plate: str = "",
        valid_from: str | datetime | None = None,
    ) -> dict[str, Any]:
        role, actor_id, actor_name = _resolve_pass_actor(actor, self.people_store)
        if role not in _PASS_CREATOR_ROLES:
            return {"ok": False, "error": "forbidden", "message": "只有家人可以登记访客通行证。"}
        try:
            vp = self.store.issue(
                name=name,
                car_plate=car_plate,
                valid_from=valid_from,
                valid_until=valid_until,
                created_by=actor_id,
                created_by_name=actor_name,
                now=self._now(),
            )
        except ValueError as exc:
            return {"ok": False, "error": "invalid_input", "message": str(exc)}
        label = f"{vp.name}（{vp.car_plate}）" if vp.car_plate else vp.name
        return {"ok": True, "pass": asdict(vp), "message": f"已登记 {label} 通行证。"}

    def change(
        self,
        actor: Any,
        pass_id: str,
        *,
        name: str = "",
        car_plate: str = "",
        valid_from: str | datetime | None = None,
        valid_until: str | datetime | None = None,
    ) -> dict[str, Any]:
        """What is left empty stays as it was."""
        role, _, _ = _resolve_pass_actor(actor, self.people_store)
        if role not in _PASS_CREATOR_ROLES:
            return {"ok": False, "error": "forbidden", "message": "只有家人可以修改访客通行证。"}
        old = self.store.get(pass_id)
        if old is None or old.revoked_at is not None:
            return {"ok": False, "error": "not_found", "message": "找不到这张访客通行证。"}
        first = old.valid_from_dt if valid_from is None else _parse_pass_dt(valid_from)
        last = old.valid_until_dt if valid_until is None else _parse_pass_dt(valid_until)
        if first is None or last is None or last < first or last < self._now():
            return {"ok": False, "error": "invalid_input", "message": "通行证有效期时间不合理。"}
        vp = self.store.update(
            old.pass_id, name=str(name or "").strip() or old.name, car_plate=car_plate or old.car_plate, valid_from=first, valid_until=last
        )
        return {"ok": True, "pass": asdict(vp)}

    def guard_note(self, wa_id: str) -> str:
        """Who is expected today, for the guard at the gate. Empty for everybody else."""
        person = self.people_store.identify_wa_id(wa_id) if self.people_store is not None else None
        if person is None or person.role not in _PASS_GUARD_ROLES:
            return ""
        today = self._now().date()
        lines = []
        for vp in self.store.list_passes(now=self._now()):
            first, last = vp.valid_from_dt, vp.valid_until_dt
            if first.date() > today:
                continue
            start = f"{first:%H:%M}" if first.date() == today else "00:00"
            end = f"{last:%H:%M}" if last.date() == today else "23:59"
            lines.append(f"{vp.name}，{f'车牌 {vp.car_plate}' if vp.car_plate else '没有登记车牌'}，{start}–{end}")
        return "\n".join(["今天的访客 / Visitors today:", *lines]) if lines else ""

    def revoke(self, actor: Any, pass_id: str) -> dict[str, Any]:
        role, actor_id, _ = _resolve_pass_actor(actor, self.people_store)
        if role not in _PASS_CREATOR_ROLES:
            return {"ok": False, "error": "forbidden", "message": "只有家人可以取消访客通行证。"}
        vp = self.store.revoke(pass_id, revoked_by=actor_id, now=self._now())
        if vp is None:
            return {"ok": False, "error": "not_found", "message": "找不到这张访客通行证。"}
        label = f"{vp.name}（{vp.car_plate}）" if vp.car_plate else vp.name
        return {"ok": True, "pass": asdict(vp), "message": f"已取消 {label} 通行证。"}

    def list_passes(self, actor: Any) -> dict[str, Any]:
        role, _, _ = _resolve_pass_actor(actor, self.people_store)
        if role not in _PASS_CREATOR_ROLES and role not in _PASS_GUARD_ROLES:
            return {"ok": False, "error": "forbidden", "passes": [], "message": "无权查看访客通行证。"}
        is_guard = role in _PASS_GUARD_ROLES
        passes = self.store.list_passes(now=self._now(), guard=is_guard)
        return {"ok": True, "passes": [_serialize_pass(vp, guard=is_guard) for vp in passes]}

    def check_plate(self, actor: Any, car_plate: str) -> dict[str, Any]:
        role, _, _ = _resolve_pass_actor(actor, self.people_store)
        if role not in _PASS_CREATOR_ROLES and role not in _PASS_GUARD_ROLES:
            return {"ok": False, "error": "forbidden", "allowed": False, "passes": [], "message": "无权查询访客车牌。"}
        is_guard = role in _PASS_GUARD_ROLES
        passes = self.store.list_passes(now=self._now(), guard=is_guard, car_plate=car_plate)
        return {
            "ok": True,
            "allowed": bool(passes),
            "passes": [_serialize_pass(vp, guard=is_guard) for vp in passes],
        }


def register_visitor_pass_tool(backend: Any, service: VisitorPassService) -> None:
    def actor() -> Any:
        return backend.person_registry.find_person(backend.caller)

    def handle(args: dict[str, Any]) -> dict[str, Any]:
        action = args.get("action")
        fields = {key: args[key] for key in ("name", "car_plate", "valid_from", "valid_until") if args.get(key)}
        if action == "list":
            result = service.list_passes(actor())
        elif action == "issue":
            result = service.issue(actor(), **fields)
        elif action == "change":
            result = service.change(actor(), args["pass_id"], **fields)
        else:
            result = service.revoke(actor(), args["pass_id"])
        return result if result["ok"] else {"ok": False, "error": result["message"]}

    def readback(args: dict[str, Any], result: dict[str, Any]) -> bool:
        return service.store.get(result["pass"]["pass_id"]) == VisitorPass(**result["pass"]) and (
            args.get("action") != "revoke" or bool(result["pass"]["revoked_at"])
        )

    backend.register("visitor_pass_manage", handle, read_actions=("list",), readback=readback)
