"""ToolBackend protocol and honest LiveBackend for real Butler customers."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .permissions import TOOL_ACTIONS, extract_tool_action, is_default_allowed

logger = logging.getLogger(__name__)

_LATIN_RE = re.compile(r"[A-Za-z]")

HandlerFn = Callable[[dict[str, Any]], dict[str, Any]]
ReadbackFn = Callable[[dict[str, Any], dict[str, Any]], bool]
MutatesPredicate = Callable[[dict[str, Any]], bool]

_ERR_NOT_AVAILABLE = "这个功能目前还没有开通，暂时用不了。"
_ERR_NO_PERMISSION = "这件事不在您的权限里，我不能办。"
_ERR_FAILED = "操作执行失败，请稍后再试。"
_ERR_UNCONFIRMED = "操作已发出，但没能确认是否真的生效，请您检查一下。"

_SAFE_TARGET_OUTCOMES = frozenset({"done", "already", "offline", "unconfirmed", "failed", "denied"})
_DEFAULT_OUTCOME_MESSAGES: dict[str, str] = {
    "done": "已操作完成",
    "already": "本来就已经是这个状态",
    "offline": "设备目前离线，无法控制",
    "unconfirmed": "指令已发出，但没能确认是否生效",
    "failed": "操作失败，请稍后再试",
    "denied": "没有权限控制这个设备",
}


def _sanitize_target_list(raw_list: Any, *, default_outcome: str) -> list[dict[str, str]]:
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw_list:
        if isinstance(item, dict):
            outcome = str(item.get("outcome") or default_outcome)
            if outcome not in _SAFE_TARGET_OUTCOMES:
                outcome = default_outcome
            msg = str(item.get("message") or item.get("reason") or "").strip()
            if not msg or _LATIN_RE.search(msg):
                msg = _DEFAULT_OUTCOME_MESSAGES[outcome]
            entry: dict[str, str] = {"outcome": outcome, "message": msg}
            for field in ("name", "room"):
                val = str(item.get(field) or "").strip()
                if val and not _LATIN_RE.search(val):
                    entry[field] = val
            out.append(entry)
        elif isinstance(item, str):
            text = item.strip()
            if text and not _LATIN_RE.search(text):
                out.append({"outcome": default_outcome, "message": text})
            else:
                out.append({"outcome": default_outcome, "message": _DEFAULT_OUTCOME_MESSAGES[default_outcome]})
    return out

_READ_ONLY_TOOLS = frozenset(
    {
        "home_lookup",
        "vault_find",
        "weather_ask",
        "location_ask",
        "profile_ask",
        "history_search",
        "camera_ask",
    }
)

_MIXED_TOOL_READ_ACTIONS: dict[str, frozenset[str]] = {
    "calendar_manage": frozenset({"list"}),
    "reminder_manage": frozenset({"list"}),
    "automation_manage": frozenset({"list"}),
    "list_manage": frozenset({"list"}),
    "memory_manage": frozenset({"list", "search"}),
    "visitor_pass_manage": frozenset({"list"}),
    "access_manage": frozenset({"list"}),
    "config_propose": frozenset({"list"}),
}

def _norm(text: str) -> str:
    return "".join(str(text or "").strip().lower().split())


def _default_error_for_status(status: str) -> str:
    if status == "no_permission":
        return _ERR_NO_PERMISSION
    if status == "not_available":
        return _ERR_NOT_AVAILABLE
    if status == "unconfirmed":
        return _ERR_UNCONFIRMED
    return _ERR_FAILED


@runtime_checkable
class ToolBackend(Protocol):
    caller: str
    chat_type: str
    current_goal: str
    chat_id: str
    embed_fn: Any
    person_registry: Any
    history_store: Any

    def visible_pending(self) -> list[dict[str, Any]]: ...
    def visible_staged_uploads(self) -> list[dict[str, Any]]: ...
    def caller_people_view(self) -> str: ...
    def default_room(self, caller: str | None = None) -> str: ...
    def available_tools(self) -> frozenset[str]: ...
    def execute(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class _RegisteredTool:
    handler: HandlerFn
    mutates: bool | MutatesPredicate
    readback: ReadbackFn | None


class LiveBackend:
    """Real-customer tool backend with zero invented fixtures and mandatory read-back."""

    def __init__(
        self,
        *,
        caller: str = "",
        chat_type: str = "dm",
        chat_id: str = "",
        embed_fn: Any = None,
        person_registry: Any = None,
        history_store: Any = None,
        permission_store: Any = None,
    ) -> None:
        self.caller: str = caller
        self.chat_type: str = chat_type
        self.current_goal: str = ""
        self.chat_id: str = chat_id
        self.embed_fn: Any = embed_fn
        self.person_registry: Any = person_registry
        self.history_store: Any = history_store
        self.history_embed_fn: Any = None  # apart from embed_fn: lists and devices are not to change with it
        self.permission_store: Any = permission_store
        self.relay: Any = None  # set when messages can be passed on
        self.schedules: Any = None  # set when devices can be switched at a set time
        self.visitor: Any = None  # the person outside the family whose message is quoted, if any
        self.asked_devices: list[dict[str, str]] = []  # those asked about, when that question is quoted
        self._handlers: dict[str, _RegisteredTool] = {}
        self._register_builtin_handlers()

    def _register_builtin_handlers(self) -> None:
        self.register("history_search", self._tool_history_search, mutates=False)
        self.register(
            "config_propose",
            self._tool_config_propose,
            read_actions=("list",),
            readback=self._readback_config_propose,
        )

    def visible_pending(self) -> list[dict[str, Any]]:
        return []

    def visible_staged_uploads(self) -> list[dict[str, Any]]:
        return []

    def caller_people_view(self) -> str:
        if self.person_registry is None:
            return ""
        return str(self.person_registry.render_caller_view(self.caller) or "")

    def default_room(self, caller: str | None = None) -> str:
        if self.person_registry is None:
            return ""
        person = self.person_registry.find_person(caller or self.caller)
        if person is None:
            return ""
        return str(person.default_room or "")

    def available_tools(self) -> frozenset[str]:
        avail: set[str] = set()
        for tool_name, entry in self._handlers.items():
            if tool_name == "history_search" and entry.handler == self._tool_history_search:
                if self.history_store is None or not str(self.chat_id or "").strip():
                    continue
            if tool_name == "config_propose" and entry.handler == self._tool_config_propose:
                if self.person_registry is None:
                    continue
            if tool_name == "access_manage" and self.chat_type != "dm":
                continue
            if tool_name == "visitor_manage" and self.visitor is None:
                continue
            avail.add(tool_name)
        return frozenset(avail)

    def register(
        self,
        tool_name: str,
        handler: HandlerFn,
        *,
        mutates: bool | MutatesPredicate | None = None,
        read_actions: Collection[str] | None = None,
        readback: ReadbackFn | None = None,
    ) -> None:
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise ValueError("tool_name must be a non-empty string")
        if not callable(handler):
            raise TypeError(f"handler for {tool_name!r} must be callable")
        if mutates is not None and read_actions is not None:
            raise ValueError("Specify either mutates or read_actions, not both")
        if readback is not None and not callable(readback):
            raise TypeError(f"readback for {tool_name!r} must be callable")

        mutates_check: bool | MutatesPredicate
        can_mutate: bool
        if read_actions is not None:
            allowed = frozenset(str(a) for a in read_actions)
            mutates_check = lambda a, _r=allowed: str(a.get("action") or "") not in _r
            can_mutate = True
        elif mutates is not None:
            if callable(mutates):
                mutates_check = mutates
                can_mutate = True
            else:
                mutates_check = bool(mutates)
                can_mutate = bool(mutates)
        elif tool_name in _READ_ONLY_TOOLS:
            mutates_check = False
            can_mutate = False
        elif tool_name in _MIXED_TOOL_READ_ACTIONS:
            allowed = _MIXED_TOOL_READ_ACTIONS[tool_name]
            mutates_check = lambda a, _r=allowed: str(a.get("action") or "") not in _r
            can_mutate = True
        elif tool_name in TOOL_ACTIONS:
            mutates_check = True
            can_mutate = True
        else:
            can_mutate = readback is not None
            mutates_check = can_mutate

        if can_mutate and readback is None:
            raise ValueError(f"Tool {tool_name!r} can mutate state and requires a readback check")

        self._handlers[tool_name] = _RegisteredTool(
            handler=handler,
            mutates=mutates_check,
            readback=readback,
        )

    def _sanitize_error_result(self, tool_name: str, result: dict[str, Any]) -> dict[str, Any]:
        status = str(result.get("status") or "failed")
        err = str(result.get("error") or "").strip()
        if not err or _LATIN_RE.search(err):
            logger.warning(
                "Replaced non-customer-safe error message for %s (status=%s): %r",
                tool_name,
                status,
                err,
            )
            err = _default_error_for_status(status)
        cleaned: dict[str, Any] = {"ok": False, "status": status, "error": err}
        if isinstance(result.get("controlled"), list) or isinstance(result.get("failed"), list):
            cleaned["controlled"] = _sanitize_target_list(result.get("controlled"), default_outcome="done")
            cleaned["failed"] = _sanitize_target_list(result.get("failed"), default_outcome="failed")
        return cleaned

    def _check_permission(self, tool_name: str, args: dict[str, Any]) -> bool:
        if self.person_registry is None:
            return True
        person = self.person_registry.find_person(self.caller)
        if person is None:
            return False
        action = extract_tool_action(tool_name, args)
        if self.permission_store is not None:
            return bool(self.permission_store.is_allowed(person.role, tool_name, action))
        return is_default_allowed(person.role, tool_name, action)

    def execute(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        call_args = args if isinstance(args, dict) else {}
        if not self._check_permission(tool_name, call_args):
            return {"ok": False, "status": "no_permission", "error": _ERR_NO_PERMISSION}

        entry = self._handlers.get(tool_name)
        if entry is None:
            return {"ok": False, "status": "not_available", "error": _ERR_NOT_AVAILABLE}

        try:
            is_mutating = bool(entry.mutates(call_args)) if callable(entry.mutates) else bool(entry.mutates)
            result = entry.handler(call_args)
        except Exception:
            logger.exception("Tool handler failed for %s", tool_name)
            return {"ok": False, "status": "failed", "error": _ERR_FAILED}

        if not isinstance(result, dict):
            logger.error("Tool handler for %s returned non-dict: %r", tool_name, type(result).__name__)
            return {"ok": False, "status": "failed", "error": _ERR_FAILED}

        if result.get("ok") is not True:
            return self._sanitize_error_result(tool_name, result)

        if is_mutating:
            assert entry.readback is not None
            try:
                confirmed = entry.readback(call_args, result)
            except Exception:
                logger.exception("Read-back check failed for %s", tool_name)
                return {"ok": False, "status": "unconfirmed", "error": _ERR_UNCONFIRMED}
            if confirmed is not True:
                logger.warning("Read-back check did not confirm change for %s", tool_name)
                return {"ok": False, "status": "unconfirmed", "error": _ERR_UNCONFIRMED}

        return result

    def _tool_history_search(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.history_store is None:
            return {
                "ok": False,
                "status": "not_available",
                "error": "聊天记录搜索功能目前还没有开通，暂时查不了。",
            }
        if not str(self.chat_id or "").strip():
            return {
                "ok": False,
                "status": "not_available",
                "error": "当前对话还没有接入聊天记录，暂时查不了。",
            }
        limit = int(args.get("limit") or 5)
        result = self.history_store.search(
            chat_id=self.chat_id,
            query=str(args.get("query") or ""),
            after=str(args.get("after") or ""),
            before=str(args.get("before") or ""),
            limit=limit + 1,
            embed_fn=self.history_embed_fn or self.embed_fn,
        )
        # The message being answered is already in the history; it is not something said before.
        asking = str(self.current_goal or "")
        result["matches"] = [m for m in result["matches"] if not (m["role"] == "user" and m["body"] == asking[:220])][:limit]
        result["total_matches"] = len(result["matches"])
        return result

    def _translate_alias_error(self, raw_error: str) -> str:
        low = raw_error.lower()
        if "alias cannot be empty" in low:
            return "请说明要设置的称呼。"
        if "target person not found" in low:
            return "没有找到这位家人，请确认名字后再试。"
        if "caller not found" in low:
            return "暂时无法确认您的身份，没能保存称呼。"
        if "invalid scope" in low:
            return "设置范围不对，暂时没能保存。"
        return "称呼设置失败，请稍后再试。"

    def _tool_config_propose(self, args: dict[str, Any]) -> dict[str, Any]:
        if args.get("table") != "person_aliases":
            return {
                "ok": False,
                "status": "not_available",
                "error": "这项设置功能目前还没有开通，暂时改不了。",
            }
        if self.person_registry is None:
            return {
                "ok": False,
                "status": "not_available",
                "error": "家人称呼功能目前还没有开通，暂时用不了。",
            }
        act = args.get("action")
        scope = str(args.get("scope") or "self")
        if act == "list":
            return {
                "ok": True,
                "table": "person_aliases",
                "scope": scope,
                "view": self.person_registry.render_caller_view(self.caller),
            }
        if act == "set":
            res = self.person_registry.set_alias(
                caller_ref=self.caller,
                alias=str(args.get("key") or ""),
                target_ref=str(args.get("value") or ""),
                scope=scope,
            )
            if not res.get("ok"):
                return {
                    "ok": False,
                    "status": "failed",
                    "error": self._translate_alias_error(str(res.get("error") or "")),
                }
            return {**res, "table": "person_aliases", "action": "set", "workflow_complete": True}
        if act == "delete":
            res = self.person_registry.delete_alias(
                caller_ref=self.caller,
                alias=str(args.get("key") or ""),
                scope=scope,
            )
            if not res.get("ok"):
                return {
                    "ok": False,
                    "status": "failed",
                    "error": self._translate_alias_error(str(res.get("error") or "")),
                }
            if not res.get("removed"):
                return {
                    "ok": False,
                    "status": "failed",
                    "error": "没有找到这个称呼，所以没有删掉。",
                }
            return {**res, "table": "person_aliases", "action": "delete", "workflow_complete": True}
        return {
            "ok": False,
            "status": "not_available",
            "error": "称呼记录目前还不支持恢复，请重新设置。",
        }

    def _readback_config_propose(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        if self.person_registry is None or args.get("table") != "person_aliases":
            return False
        act = args.get("action")
        scope = str(args.get("scope") or "self")
        alias_norm = _norm(str(args.get("key") or ""))
        if not alias_norm:
            return False
        if act == "set":
            target = self.person_registry.find_person(str(args.get("value") or ""))
            if target is None:
                return False
            if scope == "self":
                caller_rec = self.person_registry.find_person(self.caller)
                if caller_rec is None:
                    return False
                pmap = self.person_registry.perspective_aliases.get(caller_rec.person_id) or {}
                return pmap.get(alias_norm) == target.person_id
            if scope == "family":
                return any(_norm(a) == alias_norm for a in target.global_aliases)
            return False
        if act == "delete":
            if scope == "self":
                caller_rec = self.person_registry.find_person(self.caller)
                if caller_rec is None:
                    return False
                pmap = self.person_registry.perspective_aliases.get(caller_rec.person_id) or {}
                return alias_norm not in pmap
            if scope == "family":
                return all(
                    all(_norm(a) != alias_norm for a in rec.global_aliases)
                    for rec in self.person_registry.people.values()
                )
            return False
        return False
