"""Passing a family member's words on to another one, and taking them back.

The steps are those of Apple's INSendMessageIntentHandling: resolve the recipient, resolve the content, make sure it
can be sent, send. The recipient comes from the real list of people, never from matching words.
https://developer.apple.com/documentation/intents/insendmessageintenthandling
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .backend import LiveBackend
from .identity import PersonRecord
from .message_store import MessageStore
from .waha_adapter import deliver

logger = logging.getLogger(__name__)

FAMILY_GROUP = "family_group"


class RelayStore:
    """What was passed on, from whom to whom, and which WhatsApp message it became."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS relays (
                    relay_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sender_person_id TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    wa_msg_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    withdrawn_at REAL
                );
                CREATE TABLE IF NOT EXISTS relay_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                """
            )

    def add(self, sender_person_id: str, recipient: str, chat_id: str, text: str, wa_msg_id: str) -> int:
        with self._lock, self._conn:
            return self._conn.execute(
                "INSERT INTO relays (sender_person_id, recipient, chat_id, text, wa_msg_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (sender_person_id, recipient, chat_id, text, wa_msg_id, time.time()),
            ).lastrowid

    def get(self, relay_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM relays WHERE relay_id = ?", (relay_id,)).fetchone()
        return dict(row) if row else None

    def latest_of(self, sender_person_id: str, limit: int) -> list[dict[str, Any]]:
        """Newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM relays WHERE sender_person_id = ? ORDER BY relay_id DESC LIMIT ?", (sender_person_id, limit)
            ).fetchall()
        return [dict(row) for row in rows]

    def withdraw(self, relay_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE relays SET withdrawn_at = ? WHERE relay_id = ?", (time.time(), relay_id))

    @property
    def family_group(self) -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM relay_settings WHERE key = 'family_group'").fetchone()
        return row["value"] if row else ""

    @family_group.setter
    def family_group(self, chat_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("INSERT OR REPLACE INTO relay_settings VALUES ('family_group', ?)", (chat_id,))

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class RelayService:
    def __init__(
        self,
        *,
        store: RelayStore,
        backend: LiveBackend,
        waha_client: Any,
        message_store: MessageStore,
        on_sent: Callable[[str, PersonRecord | None, str], None] | None = None,
    ) -> None:
        """`on_sent(chat_id, recipient, text)` lets the recipient's own conversation know what was said there."""
        self.store = store
        self.backend = backend
        self.waha_client = waha_client
        self.message_store = message_store
        self.on_sent = on_sent

    def recipients(self) -> list[tuple[str, str]]:
        """(id, name as the speaker knows them) of everyone in the family but the speaker."""
        people = self.backend.person_registry
        caller = people.find_person(self.backend.caller) if people is not None else None
        if caller is None:
            return []
        out = []
        for person in people._household_members():
            if person.person_id != caller.person_id:
                word = people.relation_to(caller, person)
                out.append((person.person_id, f"{word}（{person.canonical_name}）" if word else person.canonical_name))
        return [*out, (FAMILY_GROUP, "大家（家庭群）")] if self.store.family_group else out

    def sent_by_caller(self, limit: int = 5) -> list[dict[str, Any]]:
        people = self.backend.person_registry
        caller = people.find_person(self.backend.caller) if people is not None else None
        return self.store.latest_of(caller.person_id, limit) if caller is not None else []

    def handle(self, args: dict[str, Any]) -> dict[str, Any]:
        people = self.backend.person_registry
        caller = people.find_person(self.backend.caller) if people is not None else None
        if caller is None:
            return {"ok": False, "error": "不确定是谁在说话，没有送出。"}
        if args.get("relay_id"):
            return self._take_back(caller, int(args["relay_id"]))
        return self._send(caller, str(args.get("to") or ""), str(args.get("text") or "").strip())

    def _send(self, caller: PersonRecord, to: str, text: str) -> dict[str, Any]:
        if not text:
            return {"ok": False, "error": "没有说要传什么话，没有送出。"}
        person = None if to == FAMILY_GROUP else self.backend.person_registry.find_person(to)
        chat_id = self.chat_of(to)
        # By name: 对方 is who is talking to the butler, and with 这个人 they were told that their own number was missing.
        whom = to if person is None else person.canonical_name
        if not chat_id:
            return {"ok": False, "error": f"还没有登记{whom}的手机号码，没有送出。"}
        message = f"{caller.title}托我{'跟大家说' if person is None else '转告您'}：\n{text}"
        status, wa_msg_id = deliver(self.waha_client, self.message_store, chat_id, message)
        if status != "sent":
            unsure = status == "unconfirmed"
            return {"ok": False, "error": f"发出去了，但没能确认{whom}有没有收到。" if unsure else "没有发出去，请稍后再试。"}
        relay_id = self.store.add(caller.person_id, to, chat_id, text, wa_msg_id)
        if self.on_sent is not None:
            try:
                self.on_sent(chat_id, person, message)
            except Exception:  # it has been delivered all the same
                logger.exception("Relay %s is missing from the recipient's conversation", relay_id)
        return {"ok": True, "relay_id": relay_id, "wa_msg_id": wa_msg_id, "text": text}

    def chat_of(self, to: str) -> str:
        """The chat this person writes from, so that their answer lands in the same conversation; empty if unknown."""
        if to == FAMILY_GROUP:
            return self.store.family_group
        person = self.backend.person_registry.find_person(to)
        if person is None:
            return ""
        if chat := self.message_store.last_dm_of(person.person_id):
            return chat
        phone = next((wa for wa in person.wa_jids if wa.endswith("@c.us")), "")
        return (self.waha_client.lookup_phone(phone) or phone) if phone else next(iter(person.wa_jids), "")

    def _take_back(self, caller: PersonRecord, relay_id: int) -> dict[str, Any]:
        relay = self.store.get(relay_id)
        if relay is None or relay["sender_person_id"] != caller.person_id:
            return {"ok": False, "error": "没有找到您传过的这句话。"}
        if relay["withdrawn_at"]:
            return {"ok": False, "error": "这句话之前已经撤回了。"}
        try:
            self.waha_client.delete_message(relay["chat_id"], relay["wa_msg_id"])
        except Exception as exc:
            logger.warning("Relay %s was not withdrawn: %s", relay_id, exc)
            return {"ok": False, "error": "没能撤回，收到的人还看得到这句话。"}
        self.store.withdraw(relay_id)
        return {"ok": True, "relay_id": relay_id, "text": relay["text"]}

    def readback(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        relay = self.store.get(int(result["relay_id"]))
        if relay is None or not relay["wa_msg_id"]:  # WhatsApp gives every message it accepts a number
            return False
        return bool(relay["withdrawn_at"]) == bool(args.get("relay_id"))


def remember_in_chat(controller: Any, history: Any, chat_id: str, person: PersonRecord | None, text: str) -> None:
    """The recipient's own conversation holds the message too, so 跟他说好 makes sense when they answer."""
    if history is not None:
        history.append(
            chat_id=chat_id,
            body=text,
            sender_name="管家",
            sender_id="butler",
            role="assistant",
            chat_type="dm" if person is not None else "group",
            source="text",
        )
    sessions = getattr(controller, "sessions", None)
    if sessions is None or person is None:
        return
    from agentscope.message import AssistantMsg

    session = sessions.load(chat_id, person.canonical_name)
    session.state.context.append(AssistantMsg("Butler", text))
    sessions.save(chat_id, person.canonical_name, session)


def register_relay_tool(backend: LiveBackend, service: RelayService) -> None:
    backend.relay = service
    backend.register("relay_message", service.handle, mutates=True, readback=service.readback)
