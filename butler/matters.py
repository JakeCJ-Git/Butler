"""Matters of one conversation that are not finished: something is missing, or a yes is awaited.

They are kept among the saved entries of the conversation, so a restart loses nothing. As in Rasa's dialogue stack, an
interrupted matter stays below and comes back when the other order is done.
https://rasa.com/docs/reference/primitives/patterns/
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

OPEN = "open"  # among a conversation's entries: the list of matters, the one asked about last at the end
# Rasa's default session_expiration_time, 60 minutes: https://rasa.com/docs/reference/config/domain/
EXPIRY = timedelta(minutes=60)
_EMPTY = (None, "", [], "没说")


def alive(matters: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    return [m for m in matters if now - datetime.fromisoformat(m["at"]) < EXPIRY]


def subject(matter: dict[str, Any]) -> str:
    """What the matter is about, in the words the tool was called with."""
    if matter.get("read_back"):
        return str(matter["read_back"])
    args = matter.get("args") or {}
    for keys in (("to", "words"), ("title",), ("text",), ("things",), ("room", "device"), ("what",)):
        values = [args[k] for k in keys if args.get(k) not in _EMPTY]
        if values:
            return "，".join("、".join(map(str, v)) if isinstance(v, list) else str(v) for v in values)
    return ""


def label(matter: dict[str, Any], kind: str) -> str:
    if matter.get("read_back"):
        return f"念给对方确认的{kind}「{subject(matter)}」"
    return f"{kind}「{subject(matter)}」（还缺{matter['missing']}）"


def merge(matter: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """What was already said is kept by code, so the new call only has to bring what was missing."""
    kept = {k: v for k, v in (matter.get("args") or {}).items() if v not in _EMPTY}
    return {**args, **kept, **{k: v for k, v in args.items() if v not in _EMPTY}}


def take(matters: list[dict[str, Any]], tool: str, args: dict[str, Any]) -> dict[str, Any] | None:
    """The matter a call belongs to; none when the call is about something else."""
    same = [m for m in matters if m["tool"] == tool]
    old = lambda m: m.get("args") or {}
    for matter in same:
        keys = [k for k in ("to", "text", "title") if old(matter).get(k) not in _EMPTY and args.get(k) not in _EMPTY]
        if any(old(matter)[k] == args[k] or str(old(matter)[k]) in str(args[k]) or str(args[k]) in str(old(matter)[k]) for k in keys):
            return matter
    return next((m for m in same if not any(old(m).get(k) not in _EMPTY and args.get(k) not in _EMPTY for k in ("to", "text", "title"))), None)


def same_thing(matter: dict[str, Any], tool: str, args: dict[str, Any]) -> bool:
    keys = ("to",) if tool == "tell" else ("text", "title")
    old = matter.get("args") or {}
    return matter["tool"] == tool and any(args.get(k) not in _EMPTY and args.get(k) == old.get(k) for k in keys)


def reminder_line(matter: dict[str, Any], kind: str) -> str:
    if matter.get("read_back"):
        done = "改" if matter.get("change") else "存"
        return f"对了，刚才念的还没{done}：{matter['read_back']}，对吗？"
    named = f"「{subject(matter)}」" if subject(matter) else ""
    return f"对了，刚才的{kind}{named}还没办好，还缺：{matter['missing']}。"
