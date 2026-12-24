"""Asking the owner of a private paper before it goes to somebody else.

As with Apple's Ask to Buy, only the one asked can say yes, and no answer within 24 hours ends it:
https://support.apple.com/105055
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import notice_texts
from .backend import LiveBackend
from .reminders import now_plus8
from .waha_adapter import deliver

logger = logging.getLogger(__name__)

_VALID = timedelta(hours=24)
_YES, _NO = "可以给", "不给"
_NOT_SAID, _UNCLEAR = "没说是哪一份", "听不出"
# With 听不出给还是不给 alone for the first, 谢谢, 收到 and 等一下 were a yes and the passport was sent.
_ANSWERS = {
    "unclear": ([_UNCLEAR], "还没说给不给：只道谢、说收到、叫管家等一下、反过来问，或听不出来"),
    "no": ([_NO], "不给：不要、先不要、不方便、不用给"),
    "yes": ([_YES], "同意给，可以发出去"),
}


class ConsentStore:
    """One row per question; it survives a restart."""

    def __init__(self, db_path: str | Path = ":memory:", *, now_fn: Callable[[], datetime] | None = None) -> None:
        self._now_fn = now_fn
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        with self._lock, self._conn:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS consent_requests (request_id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " requester_id TEXT NOT NULL, owner_id TEXT NOT NULL, doc_id TEXT NOT NULL, label TEXT NOT NULL,"
                " created_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'waiting')"
            )

    def _since(self) -> float:
        return (now_plus8(self._now_fn) - _VALID).timestamp()

    def add(self, requester_id: str, owner_id: str, doc_id: str, label: str) -> int:
        with self._lock, self._conn:
            return self._conn.execute(
                "INSERT INTO consent_requests (requester_id, owner_id, doc_id, label, created_at) VALUES (?, ?, ?, ?, ?)",
                (requester_id, owner_id, doc_id, label, now_plus8(self._now_fn).timestamp()),
            ).lastrowid

    def waiting(self, owner_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM consent_requests WHERE owner_id = ? AND status = 'waiting' AND created_at > ? ORDER BY request_id",
                (owner_id, self._since()),
            ).fetchall()
        return [dict(row) for row in rows]

    def overdue(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM consent_requests WHERE status = 'waiting' AND created_at <= ?", (self._since(),)
            ).fetchall()
        return [dict(row) for row in rows]

    def latest(self, owner_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM consent_requests WHERE owner_id = ? ORDER BY request_id DESC LIMIT 1", (owner_id,)).fetchone()
        return dict(row) if row else None

    def get(self, request_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM consent_requests WHERE request_id = ?", (request_id,)).fetchone()
        return dict(row) if row else None

    def close_request(self, request_id: int, status: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE consent_requests SET status = ? WHERE request_id = ?", (status, request_id))

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class ConsentService:
    def __init__(self, *, store: ConsentStore, backend: LiveBackend, vault: Any, relay: Any) -> None:
        self.store = store
        self.backend = backend
        self.vault = vault
        self.relay = relay
        self._note = ""
        self.direct = 0  # the question the speaker is answering, when it is the last thing they were told
        self.shown: list[dict[str, Any]] = []  # what this speaker may be answering

    def _me(self) -> Any:
        people = self.backend.person_registry
        return people.find_person(self.backend.caller) if people is not None else None

    def _name(self, person_id: str) -> str:
        person = self.backend.person_registry.find_person(person_id)
        return person.title if person else person_id

    def _tell(self, person_id: str, text: str) -> bool:
        chat = self.relay.chat_of(person_id)
        if not chat:
            return False
        if deliver(self.relay.waha_client, self.relay.message_store, chat, text)[0] != "sent":
            return False
        if self.relay.on_sent is not None:
            try:
                self.relay.on_sent(chat, self.backend.person_registry.find_person(person_id), text)
            except Exception:  # it has been delivered all the same
                logger.exception("A consent message is missing from %s's conversation", person_id)
        return True

    def label(self, request: dict[str, Any]) -> str:
        return f"{self._name(request['requester_id'])}要的{request['label']}"

    def waiting(self) -> list[dict[str, Any]]:
        me = self._me()
        return self.store.waiting(me.person_id) if me else []

    def question(self, request: dict[str, Any]) -> str:
        return notice_texts.paper_wanted(self._name(request["requester_id"]), request["label"])

    def heard(self, last_said: str, asked_again: bool) -> list[dict[str, Any]]:
        """What waits for the speaker. A bare yes counts only for what they were asked last: hours later it answers something else."""
        waiting = self.waiting()
        me = self._me()
        latest = self.store.latest(me.person_id) if me else None
        if latest and latest not in waiting and latest["status"] in ("waiting", "expired") and self.question(latest) == last_said:
            waiting = [*waiting, latest]  # a yes after the 24 hours: with no form for it, one's own passport was sent instead
        self.shown = waiting
        last = [r["request_id"] for r in waiting if self.question(r) == last_said]
        self.direct = last[-1] if last else waiting[0]["request_id"] if asked_again and len(waiting) == 1 else 0
        return waiting

    def ask(self, requester: Any, row: dict[str, Any]) -> dict[str, Any]:
        owner_id, doc_id = str(row["owner_person_id"]), str(row["doc_id"])
        label = str(row["safe_label"] if row["sensitive"] else row["title"])
        owner = self._name(owner_id)
        asked = any(r["requester_id"] == requester.person_id and r["doc_id"] == doc_id for r in self.store.waiting(owner_id))
        if not asked:
            if not self._tell(owner_id, notice_texts.paper_wanted(requester.title, label)):
                return {"ok": False, "status": "failed", "error": f"这是{owner}的私密文件，想问{owner}但消息没有发出去，文件没有发。"}
            self.store.add(requester.person_id, owner_id, doc_id, label)
        self._note = f"这是{owner}的私密文件，{'之前已经' if asked else '刚刚'}私下问了{owner}，{owner}同意了才会发到你的私聊"
        return {"ok": False, "status": "waiting_owner", "error": f"{self._note}。"}

    def take_note(self) -> str:
        note, self._note = self._note, ""
        return note

    def handle(self, args: dict[str, Any]) -> dict[str, Any]:
        """{"ids": [...], "yes": bool}: the caller's answer to questions that wait for the caller."""
        mine = {r["request_id"]: r for r in self.waiting()}
        chosen = [mine[i] for i in args.get("ids") or [] if i in mine]
        if late := [r for r in self.shown if r["request_id"] in (args.get("ids") or []) and r["request_id"] not in mine]:
            who = self._name(late[0]["requester_id"])
            return {"ok": False, "error": f"过了一天，这个请求已经结束，「{late[0]['label']}」没有发给{who}；还想给的话，请{who}再说一次"}
        if not chosen:
            return {"ok": False, "error": "现在没有等你回答的文件请求。"}
        done = []
        for request in chosen:
            who = self._name(request["requester_id"])
            if args.get("yes") is not True:
                self.store.close_request(request["request_id"], "declined")
                told = self._tell(request["requester_id"], notice_texts.paper_refused(self._name(request["owner_id"]), request["label"]))
                # 没有给阿明「护照」 was read the other way round: 阿明那边确实没给小芳的护照
                done.append(f"照你的意思，「{request['label']}」不发给{who}{f'，已经告诉{who}了' if told else ''}")
                continue
            sent = self.vault.send_approved(request["doc_id"], self.relay.chat_of(request["requester_id"]))
            if sent.get("status") in ("sent", "unconfirmed"):  # an unconfirmed one may have arrived: never twice
                self.store.close_request(request["request_id"], "approved")
            if not sent.get("ok"):
                return {"ok": False, "error": sent.get("error")}
            done.append(f"「{request['label']}」已经发到{who}的私聊")
        return {"ok": True, "did": "；".join(done)}

    def readback(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        wanted = "approved" if args.get("yes") else "declined"
        return all(self.store.get(i)["status"] == wanted for i in args["ids"])

    def expire(self) -> None:
        for request in self.store.overdue():
            self.store.close_request(request["request_id"], "expired")
            owner = self._name(request["owner_id"])
            self._tell(request["requester_id"], notice_texts.paper_unanswered(owner, request["label"]))


def consent_tool(backend: Any) -> dict[str, Any]:
    service = backend.consent
    waiting = service.shown
    labels = [service.label(r) for r in waiting]
    listed = "、".join(labels)
    properties: dict[str, Any] = {}
    if len(waiting) > 1 or not service.direct:
        properties["which"] = {
            "type": "array",
            "items": {"type": "string", "enum": [*labels, _NOT_SAID]},
            "description": f"对方这句话里说到的是哪几份；只说好、可以、不行，没提到文件或要的人，就选 {_NOT_SAID}",
        }
    properties["answer"] = {"type": "string", "enum": [_YES, _NO], "description": f"{_YES} = 同意、好、可以；{_NO} = 不同意、不行"}
    last = next((r for r in waiting if r["request_id"] == service.direct), None)
    question = {"question": service.question(last), "answers": _ANSWERS, "which_for": ("yes", "no"), "instead_of": ("file", "tell")} if last else {}
    return {
        **question,
        "name": "consent",
        "description": f"对方回答管家问的话：{listed}（对方的私密文件），给不给。",
        "input_schema": {"type": "object", "properties": properties, "required": list(properties)},
        "intent": f"{'回答管家刚问的' if service.direct else '管家之前问过、还没回答的'}：{listed}，给不给",
    }


def run_consent(backend: Any, args: dict[str, Any]) -> dict[str, Any]:
    service = backend.consent
    waiting = service.shown
    which = args.get("which") or []
    chosen = [r for r in waiting if service.label(r) in which] or [r for r in waiting if r["request_id"] == service.direct]
    if waiting and not chosen:
        return {"ok": False, "missing": f"对方回答的是不是这一份：{'、'.join(map(service.label, waiting))}，给还是不给"}
    if args.get("answer") not in (_YES, _NO):
        return {"ok": False, "missing": "给还是不给"}
    return backend.execute("consent_answer", {"ids": [r["request_id"] for r in chosen], "yes": args["answer"] == _YES})


def register_consent(backend: LiveBackend, service: ConsentService) -> None:
    backend.consent = service
    service.vault.consent = service
    backend.register("consent_answer", service.handle, mutates=True, readback=service.readback)
