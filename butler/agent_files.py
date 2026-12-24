"""The file vault tool for AgentScope and helpers that record arriving files in the conversation."""

from __future__ import annotations

import copy
import re
from typing import Any

from .identity import WHOSE_OTHER, WHOSE_SELF, WHOSE_UNSAID

_SPLIT_NOTES = re.compile(r"[,，;；、\s]+")
_DOC_ID = re.compile(r"doc_\d+")
_STG_ID = re.compile(r"stg_\d+")
_VISIBILITY = {"私密": "private", "共享": "shared"}
_NO_SUCH = "没有这一份"


def _text(description: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": description, **extra}


FILE = {
    "name": "file",
    "description": "家里的文件档案：证件、单据、报价、说明书等，里面写的内容也在这里查。save 保存刚发来的图片或文件，find 查找已存文件或看里面写什么，不填 file 就列出全部，send 发文件给对方，change 改名、改备注或改私密/共享，delete 删除，restore 恢复已删文件。",
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["save", "find", "send", "change", "delete", "restore"]},
            "whose": _text(""),
            "file": _text("只有 which 里没有可选的才填：要在文件里找的词；save 时是刚发来那份的编号"),
            "title": _text("save 必填：对方说了名字就用，没说就看文件内容取一个短的中文名。change 时填新名字"),
            "notes": _text("备注或标签，几项用、隔开"),
            "visibility": {"type": "string", "enum": ["私密", "共享"], "description": "对方说要私密或共享时才填"},
            "to": {"type": "string", "enum": ["here", "dm"], "description": "send 时发哪里：here 当前聊天，dm 私聊；私密文件只能发 dm"},
        },
        "required": ["action", "whose"],
    },
}


def file_tool(backend: Any) -> dict[str, Any]:
    people = backend.person_registry
    tool = copy.deepcopy(FILE)
    choices_of_person = people.whose_choices(backend.caller) if people is not None else {}
    if choices_of_person:
        tool["input_schema"]["properties"]["whose"] = {
            "type": "string",
            "enum": list(choices_of_person),
            "description": f"这份文件是谁的（不是发给谁）：对方说是谁的就选谁，我的亲人、朋友的东西算那个人的；说自己的选 {WHOSE_SELF}；家里没有的人选 {WHOSE_OTHER}；没说是谁的选 {WHOSE_UNSAID}",
        }
    choices = getattr(backend, "file_choices", None)
    there = list(choices(str(backend.current_goal or ""))) if choices else []
    if there:
        which = {
            "type": "array",
            "items": {"type": "string", "enum": [*there, _NO_SUCH]},
            "description": f"对方说的是下面哪一份，从这里选；有几份都像、对方没说清是哪一份，就都选上；不在里面就选 {_NO_SUCH}；save 和看全部时不填",
        }
        # Before `file`: behind a free text slot the model wrote a name there instead of choosing.
        properties = tool["input_schema"]["properties"]
        tool["input_schema"]["properties"] = {"action": properties["action"], "whose": properties["whose"], "which": which, **properties}
    return tool


def _missing(what: str) -> dict[str, Any]:
    return {"ok": False, "missing": what}


def _failed(result: dict[str, Any]) -> dict[str, Any]:
    return {"ok": False, "error": result.get("error") or "没有办成。"}


def _split_notes(raw: Any) -> list[str]:
    out: list[str] = []
    for part in _SPLIT_NOTES.split(str(raw or "")):
        item = part.strip()
        if item and item not in out:
            out.append(item)
    return out


def _display_name(doc: dict[str, Any]) -> str:
    if doc.get("title") == "[SENSITIVE]":
        return str(doc.get("label") or "")
    return str(doc.get("title") or doc.get("label") or "")


def _holder(backend: Any, doc: dict[str, Any]) -> str:
    """A file belongs to the person its name mentions; without one, to whoever stored it."""
    people = backend.person_registry
    named = people.person_named_in(_display_name(doc)) if people is not None else None
    return named.canonical_name if named is not None else str(doc.get("owner") or "")


def _seen_by(backend: Any, holder: str) -> str:
    """The 4B model gave a father his own report as his father's; who it is to the speaker is a lookup, not a guess."""
    if holder == backend.caller:
        return f"{holder}，就是对方自己"
    person = backend.person_registry.find_person(holder) if backend.person_registry is not None else None
    if person is None or person.address:  # which title is whose stands above every answer
        return person.title if person is not None else holder
    called = backend.person_registry.called_by(backend.caller, holder)
    return f"{holder}，对方叫{called}" if called else holder


def _public_doc(backend: Any, doc: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "file_id": doc["doc_id"],
        "title": _display_name(doc),
        "visibility": "私密" if doc.get("visibility") == "private" else "共享",
        "whose": _seen_by(backend, _holder(backend, doc)),
    }
    tags = doc.get("tags") or []
    if tags:
        out["notes"] = "、".join(tags)
    if "expiry_when" in doc:
        out["expiry"] = doc["expiry_when"]
        out["contents"] = doc.get("contents") or "没有可以给出的文字"
    return out


def _remember_doc(entries: dict[str, dict[str, Any]], doc: dict[str, Any], *, deleted: bool = False) -> None:
    entries[doc["doc_id"]] = {
        "doc_id": doc["doc_id"],
        "title": doc.get("title") or "",
        "label": doc.get("label") or "",
        "visibility": doc.get("visibility") or "shared",
        "tags": list(doc.get("tags") or []),
        "owner": doc.get("owner") or "",
        "deleted": bool(doc.get("deleted", deleted)),
    }


def _norm(value: str) -> str:
    return "".join(value.lower().split())


def _outsiders(backend: Any, name: str) -> bool:
    """A paper of somebody outside the family says so: 租客的租约. A bare 护照 is its keeper's own."""
    owner, has_owner, _ = name.partition("的")
    return bool(has_owner) and not backend.person_registry.names_family(owner)


def _none_of(whose: str, what: str) -> dict[str, Any]:
    if whose == WHOSE_OTHER:  # "别的人的护照" was not understood, and the caller's own was sent next
        return {"ok": False, "error": f"没有对方说的{what}，什么都没有做。"}
    return {"ok": False, "error": f"没有「{whose}」的{what}，什么都没有做。"}


def _of_person(backend: Any, whose: str, docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if whose == WHOSE_OTHER:
        return [d for d in docs if _outsiders(backend, _display_name(d))]
    return [d for d in docs if _holder(backend, d) == whose or whose in _display_name(d)]


def _search(backend: Any, query: str, whose: str | None) -> dict[str, Any]:
    result = backend.execute("vault_find", {"query": query})
    kinds = ("documents", "deleted", "maybe")
    if not whose or not result.get("ok") or not any(result.get(k) for k in kinds):
        return result
    of_person = {k: _of_person(backend, whose, result.get(k) or []) for k in kinds}
    if not any(of_person.values()):
        if whose != WHOSE_OTHER and getattr(backend, "consent", None):  # "none found" would be untrue: private ones are not listed
            return {"ok": False, "error": f"能给你看的没有。{whose}的私人文件不会列出来给别人看，要哪一份就说名字，管家先问{whose}"}
        return _none_of(whose, query or "文件")
    return {**result, **of_person}


def _plain(name: str) -> str:
    return "".join(name.lower().split()).replace("的", "")


def _named(target: str, docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The documents called that. One that is only similar, or merely mentions it inside, is not acted on."""
    asked = _plain(target)
    exact = [d for d in docs if asked in {_plain(str(n or "")) for n in (d.get("title"), d.get("label"), _display_name(d))}]
    return exact if len(exact) == 1 else [d for d in docs if asked in _plain(_display_name(d))] or exact


def _chosen(backend: Any, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """The documents the model picked from the real ones, or why none of them may be used."""
    which = args.get("which") or []
    choices = getattr(backend, "file_choices", None)
    there = choices("") if which and choices else {}
    docs = [there[name] for name in dict.fromkeys(which) if name in there]
    for doc in docs:
        _remember_doc(entries, doc, deleted=doc["deleted"])
    whose = args.get("whose")
    if docs and whose and whose != backend.caller:  # asked for 小芳's passport, it must not take one's own
        docs = _of_person(backend, whose, docs)
        if not docs:
            return [], _none_of(whose, "这份文件")
    return docs, None


def _candidates(backend: Any, docs: list[dict[str, Any]], error: str) -> dict[str, Any]:
    return {"ok": False, "candidates": [_public_doc(backend, d) for d in docs], "error": error}


def _resolve_doc(
    backend: Any,
    raw_target: Any,
    entries: dict[str, dict[str, Any]],
    *,
    want_deleted: bool,
    action: str,
    whose: str | None = None,
    args: dict[str, Any] | None = None,
) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
    target = str(raw_target or "").strip()
    picked, refused = _chosen(backend, args or {}, entries)
    if refused:
        return None, None, refused
    if len(picked) > 1:
        return None, None, _candidates(backend, picked, "有几份都像，什么都没有做。请问对方要哪一份。")
    if picked:
        return picked[0]["doc_id"], entries[picked[0]["doc_id"]], None
    if _NO_SUCH in ((args or {}).get("which") or []):
        return None, None, {"ok": False, "error": f"没有对方说的这份文件{f'（{target}）' if target else ''}，什么都没有做。"}
    if not target:
        return None, None, _missing("哪份文件")
    if target in entries or _DOC_ID.fullmatch(target):
        return target, entries.get(target), None

    result = _search(backend, target, whose)
    if not result.get("ok"):
        return None, None, _failed(result)

    active = list(result.get("documents") or [])
    deleted = list(result.get("deleted") or [])
    for doc in active:
        _remember_doc(entries, doc, deleted=False)
    for doc in deleted:
        _remember_doc(entries, doc, deleted=True)

    similar = deleted if want_deleted else active
    active, deleted = _named(target, active), _named(target, deleted)
    if similar and not (active or deleted):
        return None, None, {
            "ok": False,
            "candidates": [_public_doc(backend, d) for d in similar],
            "error": f"没有叫「{target}」的文件，什么都没有做。candidates 只是有点像，像的才问对方是不是。",
        }
    if want_deleted:
        pool = deleted
        if len(pool) == 1:
            return pool[0]["doc_id"], pool[0], None
        if len(pool) > 1:
            return None, None, {
                "ok": False,
                "candidates": [_public_doc(backend, d) for d in pool],
                "error": "找到不止一份已删除的文件，请问要恢复哪一份？",
            }
        if active:
            return None, None, {
                "ok": False,
                "error": "这份文件本来就没有删除，不用恢复。",
                "files": [_public_doc(backend, d) for d in active],
            }
        return None, None, {"ok": False, "error": f"没有找到和「{target}」有关的已删除文件。"}

    pool = active
    if len(pool) == 1:
        return pool[0]["doc_id"], pool[0], None
    if len(pool) > 1:
        return None, None, {
            "ok": False,
            "candidates": [_public_doc(backend, d) for d in pool],
            "error": "找到不止一份符合的文件，请问您要哪一份？",
        }
    if deleted:
        if action == "delete":
            return None, None, {"ok": False, "error": "这份文件本来就已经删掉了。"}
        return None, None, {
            "ok": False,
            "error": "这份文件已经被删除了，需要先恢复才能操作。",
            "deleted": [_public_doc(backend, d) for d in deleted],
        }
    if result.get("maybe"):
        return None, None, {
            "ok": False,
            "candidates": [_public_doc(backend, d) for d in result["maybe"]],
            "error": "没有写着这个词的文件，什么都没有做。candidates 只是意思最接近的，可能都不是；像的才问对方是不是。",
        }
    return None, None, {"ok": False, "error": f"没有找到和「{target}」有关的文件。"}


def _save(backend: Any, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    vis_fn = getattr(backend, "visible_staged_uploads", None)
    staged = list(vis_fn() or []) if callable(vis_fn) else []
    if not staged:
        return {"ok": False, "error": "没有刚收到的文件可以保存，请先把图片或文件发给我。"}

    wanted = str(args.get("file") or "").strip()
    if len(staged) == 1:
        picked = staged[0]
    else:
        hits = [s for s in staged if wanted and wanted in (s.get("staging_id"), s.get("filename"))]
        if len(hits) != 1:
            return {
                "ok": False,
                "candidates": [
                    {"file_id": s["staging_id"], "filename": s["filename"], "when": s["when"]} for s in staged
                ],
                "error": "有好几份刚发来的文件，请问要存哪一份？",
            }
        picked = hits[0]

    title = str(args.get("title") or "").strip()
    if (
        not title
        and wanted
        and len(staged) == 1
        and wanted not in (picked.get("staging_id"), picked.get("filename"))
        and not _STG_ID.fullmatch(wanted)
    ):
        title = wanted
    title = title.removesuffix("." + str(picked["filename"]).rpartition(".")[2]).strip()
    if not title:  # a file without a name is still kept; it can be renamed
        title = str(picked.get("suggested_label") or "") or str(picked["filename"]).rpartition(".")[0] or str(picked["filename"])

    whose = args.get("whose")
    if whose and whose not in (backend.caller, WHOSE_OTHER) and whose not in title:
        title = f"{whose}的{title}"

    call: dict[str, Any] = {"staging_id": picked["staging_id"], "title": title}
    notes = str(args.get("notes") or "").strip()
    if notes:
        call["tags"] = notes
    if args.get("visibility") in _VISIBILITY:
        call["private"] = args["visibility"] == "私密"

    result = backend.execute("vault_save", call)
    if not result.get("ok"):
        return _failed(result)
    doc = {
        "doc_id": result["doc_id"],
        "title": result["title"],
        "label": result["label"],
        "visibility": result["visibility"],
        "tags": result.get("tags") or [],
        "owner": getattr(backend, "caller", ""),
        "deleted": False,
    }
    _remember_doc(entries, doc, deleted=False)
    out: dict[str, Any] = {"ok": True, "did": "save", "file": _public_doc(backend, doc)}
    if result.get("expiry_when"):
        out["expiry"] = result["expiry_when"]
    return out


def _find(backend: Any, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    picked, refused = _chosen(backend, args, entries)
    if refused:
        return refused
    if picked:
        if len(picked) <= 3:
            backend.show_file_contents(picked)
        return {"ok": True, "files": [_public_doc(backend, d) for d in picked]}
    if _NO_SUCH in (args.get("which") or []) and not args.get("file"):
        return {"ok": True, "files": "没有对方说的这份文件"}
    query = str(args.get("file") or args.get("title") or args.get("notes") or "").strip()
    known = entries.get(query) if _DOC_ID.fullmatch(query) else None
    result = _search(backend, _display_name(known) if known else query, None if known else args.get("whose"))
    if not result.get("ok"):
        return _failed(result)
    docs = [d for d in result.get("documents") or [] if known is None or d["doc_id"] == query]
    deleted = list(result.get("deleted") or [])
    for doc in docs:
        _remember_doc(entries, doc, deleted=False)
    for doc in deleted:
        _remember_doc(entries, doc, deleted=True)
    named = [d for d in docs if query in (_display_name(d), d["doc_id"])]
    opened = named if len(named) == 1 else docs if query and len(docs) <= 3 else []
    if opened:
        backend.show_file_contents(opened)
    out: dict[str, Any] = {"ok": True, "files": [_public_doc(backend, d) for d in docs] or "没有找到"}
    if docs and not opened:
        out["note"] = "这里只列了名字，没有打开看内容；要知道里面写什么，用编号再 find 那一份"
    if result.get("maybe"):
        out["files"] = out["files"] if docs else "没有写着这个词的"
        out["maybe"] = [_public_doc(backend, d) for d in result["maybe"]]
        out["note"] = (
            f"一共 {result['total']} 份文件，都找过了。maybe 只是其中意思最接近的 {len(result['maybe'])} 份，"
            "看内容判断是不是；都不像就说没找到（别人的私密文件这里看不到，也可能有）"
        )
    if deleted and not docs:
        out["deleted"] = [_public_doc(backend, d) for d in deleted]
    return out


def _send(backend: Any, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    doc_id, old, err = _resolve_doc(backend, args.get("file") or args.get("title"), entries, want_deleted=False, action="send", whose=args.get("whose"), args=args)
    if err is not None or doc_id is None:
        return err or _missing("哪份文件")
    raw_to = str(args.get("to") or "").strip()
    chat_type = getattr(backend, "chat_type", "dm")
    to = raw_to if raw_to in ("here", "dm") else ("dm" if chat_type == "dm" else "here")
    result = backend.execute("vault_send", {"doc_id": doc_id, "to": to})
    if not result.get("ok"):
        return _failed(result)
    doc = {
        "doc_id": doc_id,
        "title": result.get("title") or (old or {}).get("title") or "",
        "label": result.get("label") or (old or {}).get("label") or "",
        "visibility": (old or {}).get("visibility") or "shared",
        "tags": (old or {}).get("tags") or [],
        "owner": (old or {}).get("owner") or "",
    }
    sent_to = "私聊" if to == "dm" or chat_type == "dm" else "当前群聊"
    return {"ok": True, "did": "send", "sent_to": sent_to, "file": _public_doc(backend, doc)}


def _change(backend: Any, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    doc_id, old, err = _resolve_doc(backend, args.get("file"), entries, want_deleted=False, action="change", whose=args.get("whose"), args=args)
    if err is not None or doc_id is None:
        return err or _missing("哪份文件")
    call: dict[str, Any] = {"action": "update", "doc_id": doc_id}
    new_title = str(args.get("title") or "").strip()
    if new_title:
        call["title"] = new_title
    if "notes" in args and args["notes"] is not None:
        notes_str = str(args["notes"]).strip()
        if notes_str:
            call["tags"] = notes_str
    if args.get("visibility") in _VISIBILITY:
        call["visibility"] = _VISIBILITY[args["visibility"]]
    if not any(k in call for k in ("title", "tags", "visibility")):
        return _missing("要改成什么名字、备注，还是私密/共享")

    if old:
        same_title = "title" not in call or (old.get("title") != "[SENSITIVE]" and call["title"] == old.get("title"))
        same_tags = "tags" not in call or _split_notes(call["tags"]) == list(old.get("tags") or [])
        same_vis = "visibility" not in call or call["visibility"] == old.get("visibility")
        if same_title and same_tags and same_vis:
            return {"ok": True, "did": "没有改，本来就是这样", "file": _public_doc(backend, old)}

    result = backend.execute("vault_manage", call)
    if not result.get("ok"):
        return _failed(result)
    doc = result["document"]
    _remember_doc(entries, doc, deleted=False)
    return {"ok": True, "did": "change", "file": _public_doc(backend, doc)}


def _delete(backend: Any, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    doc_id, old, err = _resolve_doc(backend, args.get("file") or args.get("title"), entries, want_deleted=False, action="delete", whose=args.get("whose"), args=args)
    if err is not None or doc_id is None:
        return err or _missing("哪份文件")
    if old and old.get("deleted"):
        return {"ok": False, "error": "这份文件本来就已经删掉了。"}
    result = backend.execute("vault_manage", {"action": "delete", "doc_id": doc_id})
    if not result.get("ok"):
        return _failed(result)
    doc = result["document"]
    _remember_doc(entries, doc, deleted=True)
    return {"ok": True, "did": "delete", "file": _public_doc(backend, doc)}


def _restore(backend: Any, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    doc_id, old, err = _resolve_doc(backend, args.get("file") or args.get("title"), entries, want_deleted=True, action="restore", whose=args.get("whose"), args=args)
    if err is not None or doc_id is None:
        return err or _missing("哪份文件")
    if old and old.get("deleted") is False:
        return {"ok": False, "error": "这份文件本来就没有删除，不用恢复。"}
    result = backend.execute("vault_manage", {"action": "restore", "doc_id": doc_id})
    if not result.get("ok"):
        return _failed(result)
    doc = result["document"]
    _remember_doc(entries, doc, deleted=False)
    return {"ok": True, "did": "restore", "file": _public_doc(backend, doc)}


def run_file_tool(backend: Any, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    verb = args.get("action")
    handler = {
        "save": _save,
        "find": _find,
        "send": _send,
        "change": _change,
        "delete": _delete,
        "restore": _restore,
    }.get(str(verb or ""))
    if handler is None:
        return {"ok": False, "error": "不支持这个文件操作。"}
    return handler(backend, args, entries)


def file_arrival_note(
    filename: str = "", *, beginning: str = "", is_image: bool = False, locked: bool = False, unlocked: bool = False
) -> str:
    name = str(filename or "").strip()
    suffix = f"：{name}" if name else ""
    if beginning:
        suffix += f"，里面开头写着「{beginning}」"
    if unlocked:
        return f"（已解锁刚才的加密文件{suffix}）"
    if locked:
        return f"（刚发来一份加密文件{suffix}）"
    if is_image:
        return f"（刚发来一张图片{suffix}）"
    return f"（刚发来一份文件{suffix}）"


def record_file_turn(ctrl: Any, chat_id: str, caller: str, user_text: str, reply_text: str) -> None:
    """Append an arrived-file exchange into AgentScope's SessionStore so later turns remember it."""
    sessions = getattr(ctrl, "sessions", None)
    if sessions is None or not (callable(getattr(sessions, "load", None)) and callable(getattr(sessions, "save", None))):
        return
    from agentscope.message import AssistantMsg, UserMsg

    session = sessions.load(chat_id, caller)
    session.state.context.extend([UserMsg(caller, user_text), AssistantMsg("Butler", reply_text)])
    sessions.save(chat_id, caller, session)
