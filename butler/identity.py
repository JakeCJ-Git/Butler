"""Group B (#05) — Caller-scoped person registry & asymmetric kinship alias graph."""

from __future__ import annotations

import math
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from butler.heard import likeness

# Choices offered to the model where a form asks whose something is.
WHOSE_SELF = "我"
WHOSE_OTHER = "别的人"
WHOSE_UNSAID = "没说"
_SELF_PRONOUNS = frozenset({"我", "我自己", "自己", "本人"})
_TZ_PLUS8 = timezone(timedelta(hours=8))
VALID_ROLES = frozenset({"owner", "family", "security"})
_PHONE_CHARS_RE = re.compile(r"^[0-9+\-\s()]+$")


@dataclass(frozen=True)
class PersonRecord:
    person_id: str
    canonical_name: str
    role: str  # "owner" | "family" | "security" | "outsider"
    default_room: str = ""
    wa_jids: tuple[str, ...] = ()
    global_aliases: tuple[str, ...] = ()
    room_access: tuple[str, ...] = ()  # whose rooms this person may use besides their own and the shared ones
    address: str = ""  # what Butler calls this person, such as a title; canonical_name is the real name
    birthday: str = ""  # MM-DD

    @property
    def title(self) -> str:
        """How Butler speaks to this person and about them, to everybody alike."""
        return self.address or self.canonical_name


@dataclass(frozen=True)
class ResolutionResult:
    status: str  # "resolved" | "ambiguous" | "unknown"
    person: PersonRecord | None = None
    matched_alias: str = ""
    candidates: list[str] = field(default_factory=list)


def _norm(text: str) -> str:
    return "".join(str(text or "").strip().lower().split())


def _norm_jid(jid: str) -> str:
    val = str(jid or "").strip().lower()
    if val.endswith("@s.whatsapp.net"):
        return val[: -len("@s.whatsapp.net")] + "@c.us"
    return val


def normalize_whatsapp_id(raw: str) -> str:
    """Normalize a WhatsApp id or plain phone number into canonical @c.us or @lid form."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("WhatsApp 账号不能为空。")
    if "@" in text:
        if any(ch.isspace() for ch in text):
            raise ValueError("WhatsApp 账号不能包含空格。")
        lowered = text.lower()
        parts = lowered.split("@")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise ValueError(f"WhatsApp 账号格式不对：{text}")
        local, domain = parts
        if domain == "g.us":
            raise ValueError("不能把群聊账号绑定给个人。")
        if domain == "s.whatsapp.net":
            domain = "c.us"
        if domain not in ("c.us", "lid"):
            raise ValueError(f"不支持的 WhatsApp 账号格式：{text}（只支持 @c.us、@lid 或纯手机号）。")
        return f"{local}@{domain}"
    if not _PHONE_CHARS_RE.fullmatch(text):
        raise ValueError(f"手机号格式不对：{text}（只能包含数字或常见分隔符，或直接填写 @c.us / @lid 账号）。")
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) < 6:
        raise ValueError(f"手机号位数太短：{text}")
    return f"{digits}@c.us"


class PeopleStore:
    """SQLite store for household people, multiple WhatsApp ids per person, and unknown senders."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self.now_fn: Callable[[], datetime] = lambda: datetime.now(_TZ_PLUS8)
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
            CREATE TABLE IF NOT EXISTS people (
                person_id TEXT PRIMARY KEY,
                canonical_name TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('owner', 'family', 'security')),
                default_room TEXT NOT NULL DEFAULT '',
                address TEXT NOT NULL DEFAULT '',
                birthday TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS person_whatsapp_ids (
                wa_id TEXT PRIMARY KEY,
                person_id TEXT NOT NULL REFERENCES people(person_id) ON DELETE CASCADE,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_person_wa_person_id
                ON person_whatsapp_ids(person_id);
            CREATE TABLE IF NOT EXISTS person_room_access (
                person_id TEXT NOT NULL REFERENCES people(person_id) ON DELETE CASCADE,
                owner_person_id TEXT NOT NULL REFERENCES people(person_id) ON DELETE CASCADE,
                until TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (person_id, owner_person_id)
            );
            CREATE TABLE IF NOT EXISTS unknown_senders (
                wa_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL DEFAULT '',
                last_seen_epoch REAL NOT NULL,
                last_seen_iso TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_unknown_senders_last_seen
                ON unknown_senders(last_seen_epoch DESC);
            """
        )
        there = {row["name"] for row in self._conn.execute("PRAGMA table_info(people)")}
        for column in ("address", "birthday"):
            if column not in there:
                self._conn.execute(f"ALTER TABLE people ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        if "until" not in {row["name"] for row in self._conn.execute("PRAGMA table_info(person_room_access)")}:
            self._conn.execute("ALTER TABLE person_room_access ADD COLUMN until TEXT NOT NULL DEFAULT ''")
        self._conn.commit()

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("人员数据库已经关闭。")
        return self._conn

    def _wa_ids_for_locked(self, conn: sqlite3.Connection, person_id: str) -> tuple[str, ...]:
        rows = conn.execute(
            "SELECT wa_id FROM person_whatsapp_ids WHERE person_id = ? ORDER BY created_at ASC, wa_id ASC",
            (person_id,),
        ).fetchall()
        return tuple(str(r["wa_id"]) for r in rows)

    def _valid_access_locked(self, conn: sqlite3.Connection, person_id: str) -> dict[str, datetime | None]:
        """What was lent and has not ended. The end is checked at every read, so nothing has to run to take it away."""
        rows = conn.execute(
            "SELECT owner_person_id, until FROM person_room_access WHERE person_id = ? ORDER BY owner_person_id", (person_id,)
        ).fetchall()
        now = self.now_fn()
        ends = {str(r["owner_person_id"]): datetime.fromisoformat(r["until"]) if r["until"] else None for r in rows}
        return {owner: end for owner, end in ends.items() if end is None or end > now}

    def _room_access_locked(self, conn: sqlite3.Connection, person_id: str) -> tuple[str, ...]:
        return tuple(self._valid_access_locked(conn, person_id))

    def room_access_until(self, person_id: str) -> dict[str, datetime | None]:
        with self._lock:
            return self._valid_access_locked(self._conn_or_raise(), person_id)

    def set_room_access(self, person_id: str, owner_person_ids: list[str]) -> PersonRecord | None:
        """Whose rooms this person may use, all of them at once; what was lent for a while keeps its end."""
        with self._lock:
            conn = self._conn_or_raise()
            valid = self._valid_access_locked(conn, person_id)
            ends = {owner: end.isoformat() for owner, end in valid.items() if end}
            with conn:
                conn.execute("DELETE FROM person_room_access WHERE person_id = ?", (person_id,))
                conn.executemany(
                    "INSERT INTO person_room_access (person_id, owner_person_id, until) VALUES (?, ?, ?)",
                    [(person_id, owner, ends.get(owner, "")) for owner in owner_person_ids],
                )
        return self.get_person(person_id)

    def lend_room(self, person_id: str, owner_person_id: str, until: str = "") -> None:
        """One owner's room, until the given ISO time or without an end."""
        with self._lock:
            conn = self._conn_or_raise()
            with conn:
                conn.execute("INSERT OR REPLACE INTO person_room_access (person_id, owner_person_id, until) VALUES (?, ?, ?)", (person_id, owner_person_id, until))

    def take_back_room(self, person_id: str, owner_person_id: str) -> None:
        with self._lock:
            conn = self._conn_or_raise()
            with conn:
                conn.execute("DELETE FROM person_room_access WHERE person_id = ? AND owner_person_id = ?", (person_id, owner_person_id))

    def ended_loans(self, now: datetime) -> list[tuple[str, str, str]]:
        """(person, owner, end) of what has ended and the owner was not yet told about."""
        with self._lock:
            rows = self._conn_or_raise().execute("SELECT person_id, owner_person_id, until FROM person_room_access WHERE until != ''").fetchall()
        return [(str(r[0]), str(r[1]), str(r[2])) for r in rows if datetime.fromisoformat(r[2]) <= now]

    def _row_to_person_locked(self, conn: sqlite3.Connection, row: sqlite3.Row) -> PersonRecord:
        pid = str(row["person_id"])
        return PersonRecord(
            person_id=pid,
            canonical_name=str(row["canonical_name"]),
            role=str(row["role"]),
            default_room=str(row["default_room"]),
            wa_jids=self._wa_ids_for_locked(conn, pid),
            room_access=self._room_access_locked(conn, pid),
            global_aliases=(),
            address=str(row["address"]),
            birthday=str(row["birthday"]),
        )

    def add_person(
        self,
        person_id: str,
        name: str,
        role: str,
        default_room: str = "",
    ) -> PersonRecord:
        pid = str(person_id or "").strip()
        cname = str(name or "").strip()
        rval = str(role or "").strip().lower()
        room = str(default_room or "").strip()
        if not pid or any(ch.isspace() for ch in pid):
            raise ValueError("成员编号不能为空，且不能包含空格。")
        if not cname:
            raise ValueError("成员名字不能为空。")
        if rval not in VALID_ROLES:
            raise ValueError(f"角色必须是 owner、family 或 security，不能是：{role}")
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            existing = conn.execute("SELECT 1 FROM people WHERE person_id = ?", (pid,)).fetchone()
            if existing is not None:
                raise ValueError(f"成员编号已存在：{pid}")
            conn.execute(
                """
                INSERT INTO people (person_id, canonical_name, role, default_room, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (pid, cname, rval, room, now, now),
            )
            conn.commit()
            return PersonRecord(
                person_id=pid,
                canonical_name=cname,
                role=rval,
                default_room=room,
                wa_jids=(),
                global_aliases=(),
            )

    def update_person(self, person_id: str, **values: str) -> PersonRecord:
        """Change canonical_name, address, role, default_room or birthday; the person_id everything hangs on stays."""
        unknown = set(values) - {"canonical_name", "address", "role", "default_room", "birthday"}
        if unknown or not values:
            raise ValueError(f"不能改这些栏目：{unknown}")
        with self._lock:
            conn = self._conn_or_raise()
            columns = ", ".join(f"{name} = ?" for name in values)
            changed = conn.execute(
                f"UPDATE people SET {columns}, updated_at = ? WHERE person_id = ?",
                (*values.values(), time.time(), person_id),
            ).rowcount
            conn.commit()
        if not changed:
            raise ValueError(f"找不到成员：{person_id}")
        return self.get_person(person_id)

    def get_person(self, person_id: str) -> PersonRecord | None:
        pid = str(person_id or "").strip()
        if not pid:
            return None
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute("SELECT * FROM people WHERE person_id = ?", (pid,)).fetchone()
            if row is None:
                return None
            return self._row_to_person_locked(conn, row)

    def list_people(self) -> list[PersonRecord]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute("SELECT * FROM people ORDER BY created_at ASC, person_id ASC").fetchall()
            wa_rows = conn.execute(
                "SELECT person_id, wa_id FROM person_whatsapp_ids ORDER BY created_at ASC, wa_id ASC"
            ).fetchall()
            by_pid: dict[str, list[str]] = {}
            for wr in wa_rows:
                by_pid.setdefault(str(wr["person_id"]), []).append(str(wr["wa_id"]))
            return [
                PersonRecord(
                    person_id=str(r["person_id"]),
                    canonical_name=str(r["canonical_name"]),
                    role=str(r["role"]),
                    default_room=str(r["default_room"]),
                    wa_jids=tuple(by_pid.get(str(r["person_id"]), ())),
                    room_access=self._room_access_locked(conn, str(r["person_id"])),
                    global_aliases=(),
                    address=str(r["address"]),
                    birthday=str(r["birthday"]),
                )
                for r in rows
            ]

    def count_people(self) -> int:
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute("SELECT COUNT(*) AS n FROM people").fetchone()
            return int(row["n"])

    def bind(self, whatsapp_id: str, person_id: str) -> str:
        wa_id = normalize_whatsapp_id(whatsapp_id)
        pid = str(person_id or "").strip()
        if not pid:
            raise ValueError("成员编号不能为空。")
        now = time.time()
        with self._lock:
            conn = self._conn_or_raise()
            person_row = conn.execute("SELECT 1 FROM people WHERE person_id = ?", (pid,)).fetchone()
            if person_row is None:
                raise ValueError(f"找不到成员：{pid}")
            bound_row = conn.execute(
                "SELECT person_id FROM person_whatsapp_ids WHERE wa_id = ?",
                (wa_id,),
            ).fetchone()
            if bound_row is not None:
                existing_pid = str(bound_row["person_id"])
                if existing_pid != pid:
                    raise ValueError(
                        f"这个 WhatsApp 账号已经绑定给 {existing_pid} 了，请先解绑再重新绑定。"
                    )
            else:
                conn.execute(
                    "INSERT INTO person_whatsapp_ids (wa_id, person_id, created_at) VALUES (?, ?, ?)",
                    (wa_id, pid, now),
                )
            conn.execute("DELETE FROM unknown_senders WHERE wa_id = ?", (wa_id,))
            conn.commit()
            return wa_id

    def unbind(self, whatsapp_id: str) -> bool:
        wa_id = normalize_whatsapp_id(whatsapp_id)
        with self._lock:
            conn = self._conn_or_raise()
            cur = conn.execute("DELETE FROM person_whatsapp_ids WHERE wa_id = ?", (wa_id,))
            conn.commit()
            return cur.rowcount > 0

    def identify_wa_id(self, whatsapp_id: str) -> PersonRecord | None:
        wa_id = _norm_jid(whatsapp_id)
        if not wa_id:
            return None
        with self._lock:
            conn = self._conn_or_raise()
            row = conn.execute(
                """
                SELECT p.* FROM people p
                JOIN person_whatsapp_ids b ON b.person_id = p.person_id
                WHERE b.wa_id = ?
                """,
                (wa_id,),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_person_locked(conn, row)

    def record_unknown_sender(
        self,
        wa_id: str,
        display_name: str = "",
        seen_at: float | None = None,
    ) -> None:
        nid = _norm_jid(wa_id)
        if not nid:
            return
        dname = str(display_name or "").strip()
        epoch = float(seen_at) if seen_at is not None else time.time()
        iso_val = datetime.fromtimestamp(epoch, tz=_TZ_PLUS8).isoformat(timespec="seconds")
        with self._lock:
            conn = self._conn_or_raise()
            conn.execute(
                """
                INSERT INTO unknown_senders (wa_id, display_name, last_seen_epoch, last_seen_iso)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(wa_id) DO UPDATE SET
                    display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE unknown_senders.display_name END,
                    last_seen_epoch = excluded.last_seen_epoch,
                    last_seen_iso = excluded.last_seen_iso
                """,
                (nid, dname, epoch, iso_val),
            )
            conn.commit()

    def list_unknown(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_raise()
            rows = conn.execute(
                """
                SELECT u.wa_id, u.display_name, u.last_seen_epoch, u.last_seen_iso
                FROM unknown_senders u
                WHERE NOT EXISTS (
                    SELECT 1 FROM person_whatsapp_ids b WHERE b.wa_id = u.wa_id
                )
                ORDER BY u.last_seen_epoch DESC, u.wa_id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


def _strip_possessive(text: str) -> str:
    s = str(text or "").strip()
    if s.startswith("我的") and len(s) > 2:
        return s[2:].strip()
    if s.startswith("我") and len(s) > 1:
        return s[1:].strip()
    return s


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class PersonRegistry:
    """Asymmetric caller-perspective alias graph with optional SQLite persistence."""

    def __init__(
        self,
        people: list[PersonRecord] | None = None,
        perspective_aliases: dict[str, dict[str, str]] | None = None,
        sqlite_path: str | Path | None = None,
        people_store: PeopleStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.people: dict[str, PersonRecord] = {}
        self._seed_perspective_aliases: dict[str, dict[str, str]] = {}
        self.perspective_aliases: dict[str, dict[str, str]] = {}
        self.shared_words: dict[str, dict[str, list[str]]] = {}
        self._people_store = people_store
        self._sqlite_path = str(sqlite_path) if sqlite_path is not None else None
        self._conn: sqlite3.Connection | None = None
        self._owns_conn = False

        for rec in people or []:
            self.people[rec.person_id] = rec
        for caller_id, mapping in (perspective_aliases or {}).items():
            cleaned_map = {
                _norm(alias): target_id for alias, target_id in mapping.items() if _norm(alias)
            }
            self._seed_perspective_aliases[caller_id] = dict(cleaned_map)
            self.perspective_aliases[caller_id] = dict(cleaned_map)

        if self._sqlite_path is None and self._people_store is not None:
            if self._people_store.db_path != ":memory:":
                self._sqlite_path = self._people_store.db_path
            else:
                self._conn = self._people_store._conn
                self._owns_conn = False
                self._ensure_alias_table()

        if self._sqlite_path is not None:
            self._init_db()
            self._owns_conn = True

        if self._people_store is not None:
            with self._lock:
                self._sync_from_store_locked()
        elif self._conn is not None:
            self._load_aliases_from_db()

    def _ensure_alias_table(self) -> None:
        if self._conn is None:
            return
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS person_aliases (
                scope TEXT NOT NULL,
                alias_norm TEXT NOT NULL,
                alias_display TEXT NOT NULL,
                target_person_id TEXT NOT NULL,
                PRIMARY KEY (scope, alias_norm)
            )
            """
        )
        self._conn.commit()

    def _init_db(self) -> None:
        assert self._sqlite_path is not None
        if self._sqlite_path != ":memory:":
            Path(self._sqlite_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._sqlite_path, check_same_thread=False)
        self._conn.execute("PRAGMA busy_timeout=5000")
        if self._sqlite_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._ensure_alias_table()

    def _sync_from_store_locked(self) -> None:
        if self._people_store is None:
            return
        fresh = self._people_store.list_people()
        self.people.clear()
        for rec in fresh:
            self.people[rec.person_id] = rec
        self.perspective_aliases = {
            cid: dict(mapping) for cid, mapping in self._seed_perspective_aliases.items()
        }
        self.shared_words = {}
        self._load_aliases_from_db()

    def _load_aliases_from_db(self) -> None:
        if self._conn is None:
            return
        rows = self._conn.execute(
            "SELECT scope, alias_norm, alias_display, target_person_id FROM person_aliases ORDER BY rowid"
        ).fetchall()
        for scope, alias_norm, alias_display, target_id in rows:
            if "," in target_id:
                self.shared_words.setdefault(scope, {})[alias_norm] = [p for p in target_id.split(",") if p in self.people]
                continue
            if target_id not in self.people:
                continue
            if scope == "family":
                rec = self.people[target_id]
                if alias_display not in rec.global_aliases:
                    self.people[target_id] = replace(
                        rec, global_aliases=rec.global_aliases + (alias_display,)
                    )
            else:
                self.perspective_aliases.setdefault(scope, {})[alias_norm] = target_id

    @classmethod
    def default_household(cls, sqlite_path: str | Path | None = None) -> PersonRegistry:
        people = [
            PersonRecord(
                person_id="p_son",
                canonical_name="少爷",
                role="owner",
                default_room="少爷房间",
                wa_jids=(),
                global_aliases=("Wei",),
            ),
            PersonRecord(
                person_id="p_mom",
                canonical_name="夫人",
                role="family",
                default_room="主卧",
                wa_jids=(),
                global_aliases=(),
            ),
            PersonRecord(
                person_id="p_dad",
                canonical_name="老爷",
                role="family",
                default_room="主卧",
                wa_jids=(),
                global_aliases=(),
            ),
            PersonRecord(
                person_id="p_gf",
                canonical_name="少奶奶",
                role="family",
                default_room="客房",
                wa_jids=(),
                global_aliases=(),
            ),
        ]
        perspective = {
            "p_son": {
                "妈": "p_mom",
                "妈妈": "p_mom",
                "老妈": "p_mom",
                "爸": "p_dad",
                "爸爸": "p_dad",
                "老爸": "p_dad",
                "女朋友": "p_gf",
                "女友": "p_gf",
            },
            "p_mom": {
                "儿子": "p_son",
                "阿伟": "p_son",
                "老公": "p_dad",
                "媳妇": "p_gf",
            },
            "p_gf": {
                "男朋友": "p_son",
                "男友": "p_son",
                "阿姨": "p_mom",
                "叔叔": "p_dad",
            },
        }
        return cls(people=people, perspective_aliases=perspective, sqlite_path=sqlite_path)

    def _household_members(self) -> list[PersonRecord]:
        return [p for p in self.people.values() if p.role in ("owner", "family")]

    def bind_jid(self, wa_id: str, person_id: str) -> str:
        norm_wa = normalize_whatsapp_id(wa_id)
        if self._people_store is not None:
            bound = self._people_store.bind(norm_wa, person_id)
            with self._lock:
                self._sync_from_store_locked()
            return bound
        with self._lock:
            rec = self.people.get(person_id)
            if rec is None:
                raise ValueError(f"找不到成员：{person_id}")
            if not any(_norm_jid(w) == norm_wa for w in rec.wa_jids):
                self.people[person_id] = replace(rec, wa_jids=rec.wa_jids + (norm_wa,))
            return norm_wa

    def identify_jid(self, jid: str) -> PersonRecord | None:
        nj = _norm_jid(jid)
        if not nj:
            return None
        with self._lock:
            self._sync_from_store_locked()
            for rec in self.people.values():
                if any(_norm_jid(wj) == nj for wj in rec.wa_jids):
                    return rec
        return None

    def find_person(self, ref: str) -> PersonRecord | None:
        key = str(ref or "").strip()
        if not key:
            return None
        nkey = _norm(key)
        with self._lock:
            self._sync_from_store_locked()
            if key in self.people:
                return self.people[key]
            for rec in self.people.values():
                if _norm(rec.canonical_name) == nkey:
                    return rec
        return None

    def display_label_for(self, viewer_ref: str, target_id: str) -> str:
        with self._lock:
            self._sync_from_store_locked()
            target = self.people.get(target_id)
            if target is None:
                return target_id
            viewer = self.find_person(viewer_ref)
            if viewer is None:
                return target.canonical_name
            pmap = self.perspective_aliases.get(viewer.person_id) or {}
            personal = [alias for alias, pid in pmap.items() if pid == target_id]
            if personal:
                short = sorted(personal, key=lambda s: (len(s), s))[0]
                return f"{target.canonical_name}({short})"
            return target.canonical_name

    def render_caller_view(self, caller_ref: str) -> str:
        """Compact O(1) caller-scoped relation view (~25 tokens; zero cross-caller leak)."""
        with self._lock:
            self._sync_from_store_locked()
            caller = self.find_person(caller_ref)
            if caller is None:
                return ""
            parts: list[str] = []
            for rec in self._household_members():
                if rec.person_id != caller.person_id:
                    # The caller's own word first: with the real name first the 4B model translated, and wrongly.
                    names = [rec.address] if rec.address else [rec.canonical_name, *(a for a in rec.global_aliases if a not in rec.canonical_name)]
                    relation = self.relation_to(caller, rec)
                    parts.append(f"{relation}（{'、'.join(names)}）" if relation else "、".join(names))
            return "、".join(parts)

    def real_names(self, caller_ref: str, text: str) -> tuple[str, list[str]]:
        """What the caller said, with every relative replaced by that person's real name.

        "爸爸" is a different person for a father than for his son, so stored words must not depend on who spoke.
        Only the nearest relations are stored; "大儿子的女朋友" is followed from one person to the next.
        Also returns the words that could not be tied to one person, with the possible people if there are several.
        """
        with self._lock:
            self._sync_from_store_locked()
            caller = self.find_person(caller_ref)
            if caller is None or not text:
                return text, []
            named = {n.lower(): p.person_id for p in self.people.values() for n in (p.canonical_name, p.address, *p.global_aliases) if n}
            own = self.perspective_aliases.get(caller.person_id) or {}
            words = {*named, *(w for m in self.perspective_aliases.values() for w in m), *(w for m in self.shared_words.values() for w in m)}
            word = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True) if len(w) > 1) or "(?!)"
            single = f"[{re.escape(''.join(w for w in own if len(w) == 1))}]" if any(len(w) == 1 for w in own) else "(?!)"
            start = re.compile(
                f"(?:我的?)?(?:(?P<word>{word})|(?P<pair>{single}{{2,}})|(?P<one>(?<=我){single}|(?<![\\u4e00-\\u9fff]){single}(?=的|房)))|我自?己?的",
                re.IGNORECASE,
            )
            following = re.compile(f"(的?)({word})", re.IGNORECASE)
            unknown: list[str] = []
            out, at = "", 0
            while (m := start.search(text, at)) is not None:
                out, at = out + text[at : m.start()], m.end()
                if m["pair"]:  # 爸妈
                    out += "和".join(self.people[own[c]].canonical_name for c in m["pair"])
                    continue
                said = m["word"] or m["one"]
                if said is None:
                    out += f"{caller.canonical_name}的"
                    continue
                before, person, missing = "", named.get(said.lower()) or own.get(said), said
                while (nxt := following.match(text, at)) is not None:
                    if nxt[2].lower() in named:
                        break
                    at = nxt.end()
                    further = (self.perspective_aliases.get(person) or {}).get(nxt[2]) if person else None
                    beside = own.get(nxt[2]) if not nxt[1] else None
                    if person and not further and beside and self._partners(person, beside):  # 爸爸妈妈
                        before, further = f"{before}{self.people[person].canonical_name}和", beside
                    person, missing = further, text[m.start() : at] if person else missing
                if person:
                    out += before + self.people[person].canonical_name
                else:
                    out += text[m.start() : at]
                    could_be = (self.shared_words.get(caller.person_id) or {}).get(missing, [])
                    unknown.append(missing + (f"（{'或'.join(self.people[p].canonical_name for p in could_be)}）" if could_be else ""))
            return out + text[at:], unknown

    def _partners(self, one: str, other: str) -> bool:
        words = self.perspective_aliases.get(one) or {}
        return any(words.get(w) == other for w in ("老公", "老婆", "男朋友", "女朋友"))

    def set_shared_word(self, caller_id: str, word: str, person_ids: list[str]) -> None:
        """A word that fits several people, such as 儿子 for parents of two."""
        self._conn.execute(
            "INSERT OR REPLACE INTO person_aliases (scope, alias_norm, alias_display, target_person_id) VALUES (?, ?, ?, ?)",
            (caller_id, _norm(word), word, ",".join(person_ids)),
        )
        self._conn.commit()

    def relation_to(self, caller: PersonRecord, person: PersonRecord) -> str:
        """The caller's first word for this person, or the way there: 弟弟, 大儿子的女朋友."""
        def first(viewer: str, target: str) -> str:
            return next((w for w, pid in (self.perspective_aliases.get(viewer) or {}).items() if pid == target), "")

        if direct := first(caller.person_id, person.person_id):
            return direct
        steps = [(first(caller.person_id, p), first(p, person.person_id)) for p in self.people]
        return next((f"{near}的{far}" for near, far in steps if near and far), "")

    def titles_for(self, caller_ref: str) -> tuple[dict[str, str], str]:
        """({弟弟（真名）, as in the forms: 二少爷}, 弟弟＝二少爷、妈妈＝夫人) for speaking to this caller."""
        with self._lock:
            caller = self.find_person(caller_ref)
            labels, same = {}, []
            for person in self._household_members() if caller is not None else []:
                if not person.address:
                    continue
                word = self.relation_to(caller, person) if person.person_id != caller.person_id else ""
                if word:
                    labels[f"{word}（{person.canonical_name}）"] = person.title
                    same.append(f"{word}＝{person.title}")
            return labels, "、".join(same)

    def names_with_title(self) -> dict[str, str]:
        with self._lock:
            self._sync_from_store_locked()
            return {name: p.title for p in self._household_members() if p.address for name in self.names_of(p)}

    def called_by(self, caller_ref: str, person_ref: str) -> str:
        """What the caller calls this person, e.g. 爸爸 / 老爸."""
        with self._lock:
            caller, person = self.find_person(caller_ref), self.find_person(person_ref)
            if caller is None or person is None:
                return ""
            aliases = self.perspective_aliases.get(caller.person_id) or {}
            return next((alias for alias, pid in aliases.items() if pid == person.person_id), "")

    def spoken_names(self) -> list[str]:
        with self._lock:
            self._sync_from_store_locked()
            return [n for p in self._household_members() for n in (p.canonical_name, *p.global_aliases)]

    def whose_examples(self, caller_ref: str) -> str:
        """The words this caller really uses for the others; fixed examples such as 我爸爸 were copied instead."""
        with self._lock:
            self._sync_from_store_locked()
            caller = self.find_person(caller_ref)
            others = [p for p in self._household_members() if caller is not None and p.person_id != caller.person_id]
            return "、".join(["我", *(self.relation_to(caller, p) or p.canonical_name for p in others)])

    def whose_choices(self, caller_ref: str) -> dict[str, str]:
        """Who something can belong to, as offered to the model -> the value the code goes on with: a real name,
        empty for nobody in particular, a word that fits several people, kept so that it is asked about,
        or WHOSE_OTHER itself for somebody outside the family."""
        with self._lock:
            self._sync_from_store_locked()
            caller = self.find_person(caller_ref)
            if caller is None:
                return {}
            choices = {WHOSE_UNSAID: "", WHOSE_SELF: caller.canonical_name}
            for rec in self._household_members():
                if rec.person_id != caller.person_id:
                    relation = self.relation_to(caller, rec)
                    label = f"{rec.canonical_name}（对方的{relation}）" if relation else rec.canonical_name
                    choices[label] = rec.canonical_name
            for word, ids in (self.shared_words.get(caller.person_id) or {}).items():
                choices[f"{word}（没说是哪一个）"] = word
            return {**choices, WHOSE_OTHER: WHOSE_OTHER}

    def room_seen_by(self, caller_ref: str, room: str) -> str:
        """Whose room it is, in the caller's words; two brothers' names in room names were mixed up by the 4B model."""
        with self._lock:
            self._sync_from_store_locked()
            caller = self.find_person(caller_ref)
            living = [p for p in self._household_members() if room and p.default_room == room]
            if caller is None or not living:
                return room
            if caller in living:
                return "您房间"
            return "和".join(p.address or self.relation_to(caller, p) or p.canonical_name for p in living) + "的房间"

    def names_family(self, text: str) -> bool:
        with self._lock:
            self._sync_from_store_locked()
            return any(p.canonical_name in text for p in self._household_members())

    def person_named_in(self, text: str) -> PersonRecord | None:
        with self._lock:
            self._sync_from_store_locked()
            named = [p for p in self._household_members() if p.canonical_name in text]
        return named[0] if len(named) == 1 else None

    def names_of(self, person: PersonRecord) -> list[str]:
        return [person.canonical_name, *person.global_aliases]

    def living_in(self, room: str) -> list[PersonRecord]:
        with self._lock:
            self._sync_from_store_locked()
            return [p for p in self._household_members() if room and p.default_room == room]

    def person_sounding_like(self, said: str) -> PersonRecord | None:
        """小散 is 小珊 as speech recognition wrote it; only when it fits one person."""
        with self._lock:
            self._sync_from_store_locked()
            fits = [p for p in self._household_members() if any(likeness(said, name) for name in self.names_of(p))]
        return fits[0] if len(fits) == 1 else None

    def _caller_visible_alias_entries(self, caller: PersonRecord | None) -> list[tuple[str, str]]:
        """Return (alias_text, target_person_id) visible ONLY to caller."""
        entries: list[tuple[str, str]] = []
        if caller is not None:
            for alias, pid in (self.perspective_aliases.get(caller.person_id) or {}).items():
                if pid in self.people:
                    entries.append((alias, pid))
        for rec in self._household_members():
            entries.append((rec.canonical_name, rec.person_id))
            if rec.address:
                entries.append((rec.address, rec.person_id))
            for ga in rec.global_aliases:
                entries.append((ga, rec.person_id))
        return entries

    def _caller_candidates(self, caller_ref: str) -> list[str]:
        caller = self.find_person(caller_ref)
        out: list[str] = []
        for rec in self._household_members():
            if caller is not None and rec.person_id == caller.person_id:
                continue
            out.append(self.display_label_for(caller_ref, rec.person_id))
        return out

    def resolve_mention(
        self,
        caller_ref: str,
        raw_mention: str,
        embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
    ) -> ResolutionResult:
        with self._lock:
            self._sync_from_store_locked()
            caller = self.find_person(caller_ref)
            cleaned = str(raw_mention or "").strip()
            if not cleaned:
                return ResolutionResult(status="unknown", candidates=self._caller_candidates(caller_ref))

            if cleaned in _SELF_PRONOUNS and caller is not None:
                return ResolutionResult(status="resolved", person=caller, matched_alias=cleaned)

            stripped = _strip_possessive(cleaned)
            n_stripped = _norm(stripped)

            # 1) Highest priority: caller-specific perspective aliases
            if caller is not None:
                pmap = self.perspective_aliases.get(caller.person_id) or {}
                if n_stripped in pmap and pmap[n_stripped] in self.people:
                    return ResolutionResult(
                        status="resolved",
                        person=self.people[pmap[n_stripped]],
                        matched_alias=stripped,
                    )

            # 2) Exact canonical_name or global_aliases (owner/family only)
            for rec in self._household_members():
                if _norm(rec.canonical_name) == n_stripped:
                    return ResolutionResult(status="resolved", person=rec, matched_alias=stripped)
                for ga in rec.global_aliases:
                    if _norm(ga) == n_stripped:
                        return ResolutionResult(status="resolved", person=rec, matched_alias=ga)

            # 3) Substring match within caller-visible aliases + global aliases
            sub_hits: dict[str, str] = {}
            for alias_text, pid in self._caller_visible_alias_entries(caller):
                na = _norm(alias_text)
                if not na:
                    continue
                if na in n_stripped or (len(n_stripped) >= 2 and n_stripped in na):
                    # Keep longest matching alias per target
                    prev = sub_hits.get(pid, "")
                    if len(na) >= len(_norm(prev)):
                        sub_hits[pid] = alias_text

            if len(sub_hits) == 1:
                pid, matched = next(iter(sub_hits.items()))
                return ResolutionResult(
                    status="resolved",
                    person=self.people[pid],
                    matched_alias=matched,
                )
            if len(sub_hits) >= 2:
                return ResolutionResult(
                    status="ambiguous",
                    candidates=[self.display_label_for(caller_ref, pid) for pid in sub_hits],
                )

            visible_entries = self._caller_visible_alias_entries(caller)

        # 4) Optional CPU embedding fallback strictly within caller-visible aliases
        if embed_fn is not None and visible_entries:
            try:
                labels = [f"{a}" for a, _ in visible_entries]
                vecs = embed_fn([stripped] + labels)
                if len(vecs) == len(labels) + 1:
                    qvec = vecs[0]
                    best_by_pid: dict[str, tuple[float, str]] = {}
                    for (alias_text, pid), vec in zip(visible_entries, vecs[1:]):
                        sim = _cosine(qvec, vec)
                        if sim >= 0.72:
                            prev_sim = best_by_pid.get(pid, (0.0, ""))[0]
                            if sim > prev_sim:
                                best_by_pid[pid] = (sim, alias_text)
                    if len(best_by_pid) == 1:
                        pid, (_, matched) = next(iter(best_by_pid.items()))
                        return ResolutionResult(
                            status="resolved",
                            person=self.people[pid],
                            matched_alias=matched,
                        )
                    if len(best_by_pid) >= 2:
                        ordered = sorted(best_by_pid.items(), key=lambda kv: kv[1][0], reverse=True)
                        return ResolutionResult(
                            status="ambiguous",
                            candidates=[self.display_label_for(caller_ref, pid) for pid, _ in ordered],
                        )
            except Exception:
                pass

        return ResolutionResult(status="unknown", candidates=self._caller_candidates(caller_ref))

    def expand_query_for_caller(self, caller_ref: str, query: str) -> list[str]:
        """Expand caller-relative terms in query (e.g. '我爸的ic') to canonical names ('老爷')."""
        q = str(query or "").strip()
        if not q:
            return []
        q_low = q.lower()
        out: list[str] = [q]
        with self._lock:
            self._sync_from_store_locked()
            caller = self.find_person(caller_ref)
            entries = self._caller_visible_alias_entries(caller)
            # Match longest alias first so '老爸' precedes '爸'
            entries_sorted = sorted(entries, key=lambda pair: len(pair[0]), reverse=True)
            for alias_text, pid in entries_sorted:
                na = _norm(alias_text)
                if not na:
                    continue
                if na in q_low:
                    rec = self.people.get(pid)
                    if rec and rec.canonical_name not in out:
                        out.append(rec.canonical_name)
        return out

    def set_alias(
        self,
        caller_ref: str,
        alias: str,
        target_ref: str,
        scope: str = "self",
    ) -> dict[str, Any]:
        alias_display = str(alias or "").strip()
        alias_norm = _norm(alias_display)
        if not alias_norm:
            return {"ok": False, "error": "alias cannot be empty"}
        with self._lock:
            self._sync_from_store_locked()
            target = self.find_person(target_ref)
            if target is None:
                return {"ok": False, "error": f"target person not found: {target_ref}"}
            if scope == "self":
                caller = self.find_person(caller_ref)
                if caller is None:
                    return {"ok": False, "error": f"caller not found: {caller_ref}"}
                db_scope = caller.person_id
            elif scope == "family":
                db_scope = "family"
            else:
                return {"ok": False, "error": f"invalid scope: {scope}"}

            if scope == "family":
                if alias_display not in target.global_aliases:
                    self.people[target.person_id] = replace(
                        target, global_aliases=target.global_aliases + (alias_display,)
                    )
            else:
                self.perspective_aliases.setdefault(db_scope, {})[alias_norm] = target.person_id

            if self._conn is not None:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO person_aliases (scope, alias_norm, alias_display, target_person_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    (db_scope, alias_norm, alias_display, target.person_id),
                )
                self._conn.commit()
        return {
            "ok": True,
            "scope": scope,
            "alias": alias_display,
            "target_person_id": target.person_id,
            "target_canonical": target.canonical_name,
        }

    def delete_alias(self, caller_ref: str, alias: str, scope: str = "self") -> dict[str, Any]:
        alias_display = str(alias or "").strip()
        alias_norm = _norm(alias_display)
        if not alias_norm:
            return {"ok": False, "error": "alias cannot be empty"}
        removed = False
        with self._lock:
            self._sync_from_store_locked()
            if scope == "self":
                caller = self.find_person(caller_ref)
                if caller is None:
                    return {"ok": False, "error": f"caller not found: {caller_ref}"}
                db_scope = caller.person_id
            elif scope == "family":
                db_scope = "family"
            else:
                return {"ok": False, "error": f"invalid scope: {scope}"}

            if scope == "family":
                for pid, rec in list(self.people.items()):
                    filtered = tuple(a for a in rec.global_aliases if _norm(a) != alias_norm)
                    if len(filtered) != len(rec.global_aliases):
                        self.people[pid] = replace(rec, global_aliases=filtered)
                        removed = True
            else:
                pmap = self.perspective_aliases.get(db_scope)
                if pmap and alias_norm in pmap:
                    del pmap[alias_norm]
                    removed = True
            if self._conn is not None:
                self._conn.execute(
                    "DELETE FROM person_aliases WHERE scope = ? AND alias_norm = ?",
                    (db_scope, alias_norm),
                )
                self._conn.commit()
        return {"ok": True, "scope": scope, "alias": alias_display, "removed": removed}

    def close(self) -> None:
        with self._lock:
            if self._conn is not None and self._owns_conn:
                self._conn.close()
            self._conn = None
