"""Counting and suggestion helpers for weekly owner reports and nightly tidy-up (no LLM)."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from . import notice_texts
from .feedback import FeedbackStore
from .history_store import ChatHistoryStore
from .identity import PersonRecord
from .memories import MemoryStore
from .message_store import MessageStore
from .reminders import TZ_PLUS8, parse_iso_plus8
from .vault import VaultStore

_FAILED_STATUSES = frozenset({"failed", "no_permission", "not_available", "unconfirmed"})
_PUNCT_SPACE_RE = re.compile(r"[\s，。！？、；：,.!?;:\"'“”‘’()（）\[\]【】]+")


def _norm_same_text(text: str) -> str:
    return _PUNCT_SPACE_RE.sub("", str(text or "").strip().lower())


def _parse_dt(raw: Any) -> datetime | None:
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(float(raw), tz=TZ_PLUS8)
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return parse_iso_plus8(text)
    return dt.replace(tzinfo=TZ_PLUS8) if dt.tzinfo is None else dt.astimezone(TZ_PLUS8)


def _classify_turn(messages: Any) -> str:
    """Classify one turn using only what follows its last user message."""
    if not isinstance(messages, list):
        return "talk"
    last_user = max((i for i, m in enumerate(messages) if isinstance(m, dict) and m.get("role") == "user"), default=-1)
    tail = messages[last_user + 1 :] if last_user >= 0 else messages

    calls: list[tuple[str, str, str]] = []
    pending: tuple[str, str] | None = None
    saw_cannot = False
    for msg in tail:
        if not isinstance(msg, dict):
            continue
        role, raw = str(msg.get("role") or ""), msg.get("content")
        if role == "tool_call":
            try:
                call = json.loads(str(raw or "{}")) if isinstance(raw, str) else raw
            except json.JSONDecodeError:
                call = {}
            name = str((call or {}).get("name") or "")
            args = (call or {}).get("arguments")
            action = str(args.get("action") or "") if isinstance(args, dict) else ""
            if name == "cannot":
                saw_cannot, pending = True, None
            elif name and name != "reply":
                pending = (name, action)
            else:
                pending = None
        elif role == "tool_response" and pending is not None:
            tool_name, action = pending
            pending = None
            status = "asked"
            try:
                resp = json.loads(str(raw or "{}")) if isinstance(raw, str) else raw
                if isinstance(resp, dict):
                    if resp.get("ok") is False or str(resp.get("status") or "") in _FAILED_STATUSES:
                        status = "fail"
                    elif resp.get("ok") is True and not resp.get("missing") and not resp.get("read_back"):
                        status = "ok"
            except json.JSONDecodeError:
                pass
            calls.append((tool_name, action, status))
    if pending is not None:
        calls.append((*pending, "asked"))

    if any(st == "fail" and not any(ln == n and la == a and lst == "ok" for ln, la, lst in calls[i + 1 :]) for i, (n, a, st) in enumerate(calls)):
        return "not_done"
    if saw_cannot:
        return "cannot"
    if any(st == "asked" for _, _, st in calls):
        return "asked"
    return "done" if any(st == "ok" for _, _, st in calls) else "talk"


def _scan_turns(history_store: ChatHistoryStore | None, *, since: datetime, until: datetime) -> list[dict[str, str]]:
    if history_store is None:
        return []
    with history_store._lock:
        rows = history_store._conn.execute(
            "SELECT chat_id, chat_type, speaker, said, intent, messages_json, ts_iso FROM model_turns ORDER BY id ASC"
        ).fetchall()
    out: list[dict[str, str]] = []
    for r in rows:
        ts_dt = _parse_dt(r["ts_iso"])
        if ts_dt is None or not (since <= ts_dt <= until):
            continue
        try:
            msgs = json.loads(str(r["messages_json"] or "[]"))
        except json.JSONDecodeError:
            msgs = []
        cat = _classify_turn(msgs)
        if cat == "talk" and "cannot" in str(r["intent"] or "").split():
            cat = "cannot"
        out.append({"category": cat, "chat_id": str(r["chat_id"] or ""), "chat_type": str(r["chat_type"] or "dm"), "speaker": str(r["speaker"] or ""), "said": str(r["said"] or "").strip()})
    return out


def weekly_counts(history_store: ChatHistoryStore | None, *, since: datetime, until: datetime) -> dict[str, int]:
    """Count each person's sentence once: total, done, not_done, cannot, asked, talk."""
    counts = {"total": 0, "done": 0, "not_done": 0, "cannot": 0, "asked": 0, "talk": 0}
    for item in _scan_turns(history_store, since=since, until=until):
        counts["total"] += 1
        counts[item["category"]] += 1
    return counts


def build_weekly_report(
    *,
    history_store: ChatHistoryStore | None,
    feedback_store: FeedbackStore | None,
    message_store: MessageStore | None,
    owners: Sequence[PersonRecord],
    since: datetime,
    until: datetime,
) -> str:
    """Build the owner's weekly summary without quoting private DMs of other family members."""
    owner_ids = {o.person_id for o in owners}
    owner_names = {n for o in owners for n in (o.canonical_name, o.address) if n}
    owner_chats = {wa for o in owners for wa in o.wa_jids if wa} | ({dm for o in owners if (dm := message_store.last_dm_of(o.person_id))} if message_store else set())

    turns = _scan_turns(history_store, since=since, until=until)
    counts = Counter(t["category"] for t in turns)

    public_issues, private_issues, seen = [], 0, set()
    for t in turns:
        if t["category"] not in ("not_done", "cannot"):
            continue
        if (t["chat_type"] == "group" or t["chat_id"] in owner_chats or t["speaker"] in owner_names) and t["said"]:
            if t["said"] not in seen:
                seen.add(t["said"])
                public_issues.append(f"{t['said']}（{'群里' if t['chat_type'] == 'group' else t['speaker']}）")
        else:
            private_issues += 1

    fb_private, fb_public = 0, []
    if feedback_store is not None:
        with feedback_store._lock:
            fb_rows = feedback_store._conn_or_raise().execute(
                "SELECT speaker_person_id, speaker_name, chat_id, chat_type, message FROM feedback_entries "
                "WHERE created_at_epoch >= ? AND created_at_epoch <= ? ORDER BY id ASC",
                (since.timestamp(), until.timestamp()),
            ).fetchall()
        for r in fb_rows:
            if str(r["chat_type"] or "dm") == "group" or str(r["speaker_person_id"] or "") in owner_ids or str(r["chat_id"] or "") in owner_chats:
                fb_public.append(f"{r['message']}（{r['speaker_name']}）")
            else:
                fb_private += 1

    if fb_private:
        fb_public.append(f"🔒 家人私聊里还有 {fb_private} 条，内容不公开")
    return notice_texts.weekly(since.date(), until.date(), counts, public_issues, private_issues, fb_public)


def find_tidy_suggestions(
    *,
    memory_store: MemoryStore | None,
    vault_store: VaultStore | None,
    owners: Sequence[PersonRecord],
    now: datetime,
) -> list[dict[str, str]]:
    """Read-only scan for exact-duplicate memories (ignoring space/punct) and unreadable vault files."""
    owner_ids = {o.person_id for o in owners}
    items: list[dict[str, str]] = []

    if memory_store is not None:
        with memory_store._lock:
            rows = memory_store._conn_or_raise().execute(
                "SELECT memory_id, owner_person_id, visibility, text FROM memories WHERE deleted = 0 ORDER BY memory_id ASC"
            ).fetchall()
        groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for r in rows:
            d = dict(r)
            if norm := _norm_same_text(d["text"]):
                groups.setdefault((str(d["visibility"]), "" if d["visibility"] == "family" else str(d["owner_person_id"]), norm), []).append(d)
        for (vis, scope, _), grp in groups.items():
            if len(grp) < 2:
                continue
            mids = [str(g["memory_id"]) for g in grp]
            key = f"tidy:mem:{','.join(sorted(mids))}"
            line = f"📝 「{grp[0]['text']}」记了 {len(mids)} 次（{'、'.join(mids)}），要不要删掉多的？" if (vis == "family" or scope in owner_ids) else "🔒 家人有一组私人记事重复了，内容不公开"
            items.append({"occasion_key": key, "line": line})

    if vault_store is not None:
        for doc in vault_store.list_documents(include_deleted=False):
            if str(doc.get("extracted_text") or "").strip():
                continue
            vis, oid = str(doc.get("visibility") or "private"), str(doc.get("owner_person_id") or "")
            label = str(doc.get("safe_label") or doc.get("title") or doc.get("doc_id") or "未命名文件").strip()
            line = f"📄 「{label}」里的字我读不到，拍清楚一点再发给我，以后一问就找得到" if (vis == "shared" or oid in owner_ids) else "🔒 家人有一份私人文件我读不到字，内容不公开"
            items.append({"occasion_key": f"tidy:doc:{doc['doc_id']}", "line": line})
        with vault_store._lock:
            locked = vault_store._conn_or_raise().execute(
                "SELECT staging_id, owner_person_id, original_filename, suggested_label FROM staged_uploads "
                "WHERE status = 'staged' AND locked_pdf = 1 AND expires_at > ? ORDER BY staging_id ASC",
                (now.timestamp(),),
            ).fetchall()
        for r in locked:
            label = str(r["suggested_label"] or r["original_filename"] or r["staging_id"]).strip()
            line = f"🔑 「{label}」有密码，我打不开，把密码发给我就能存好" if str(r["owner_person_id"] or "") in owner_ids else "🔒 家人有一份带密码的私人文件还没打开，内容不公开"
            items.append({"occasion_key": f"tidy:staged:{r['staging_id']}", "line": line})

    return items
