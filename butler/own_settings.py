"""What each person decides for themselves by talking: notices, who sees where they are, who may use their room, roles.

What changes what others may do is read back first and done after a yes, the ASK of AgentScope's permission system
(docs.agentscope.io), in the same way as a new schedule.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .backend import LiveBackend
from .location import LocationStore
from .notices import HOUSE_KINDS, NOTICE_KINDS, NOTICE_LABELS_ZH, NoticeStore

_OWNER_KINDS = ("weekly_report", "nightly_tidy")
_ROLES = {"主人": "owner", "家人": "family", "保安": "security"}
_SELF, _ON, _OFF = "对方自己", "打开", "关掉"
_MINE, _HOUSE = "我个人收的通知", "群里全家看的通知"
# In the speaker's own words: with 对方 in them, 把我的位置开放给家人看 was taken for wanting to see another.
_SHARE, _ROOM, _ROLE = "我的位置给不给家人看", "别人能不能开我房间的设备", "某个人在家里的身份"
_SEE_OTHER, _USE_OTHER = "我要看别人的位置", "我要开别人房间的设备"


def _enum(choices: list[str], description: str) -> dict[str, Any]:
    return {"type": "string", "enum": choices, "description": description}


def _person(backend: Any) -> Any:
    return backend.person_registry.find_person(backend.caller) if backend.person_registry is not None else None


def notice_tool(backend: Any) -> dict[str, Any]:
    # On or off beside each kind: with one action for all of them, or a list for each, 把早报关了，顺便开门铃通知 did the same to both.
    change = {
        "type": "object",
        "properties": {"kind": _enum([NOTICE_LABELS_ZH[k] for k in NOTICE_KINDS], "哪一种通知"), "to": _enum([_ON, _OFF], "这一种要打开还是关掉")},
        "required": ["kind", "to"],
    }
    return {
        "name": "notice",
        "description": "管家主动发的通知：look 只看有哪些、现在开着哪些、为什么没收到；change 打开或关掉。",
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["look", "change"]},
                "where": _enum([_MINE, _HOUSE], f"说到群里、大家、全家就选 {_HOUSE}，否则选 {_MINE}"),
                "changes": {"type": "array", "items": change, "description": "change 才填：一种通知一项"},
            },
            "required": ["action"],
        },
    }


def allow_tool(backend: Any) -> dict[str, Any]:
    names = [name.partition("（")[2].rstrip("）") or name for pid, name in backend.relay.recipients() if pid != "family_group"]
    return {
        "name": "allow",
        "description": "谁可以看、可以用：位置开不开放、房间的设备给不给别人开、谁是什么身份。look 只问现在是怎样，on、off 是要改。",
        "input_schema": {
            "type": "object",
            "properties": {
                "what": _enum([_SHARE, _ROOM, _ROLE, _SEE_OTHER, _USE_OTHER], "对方说的是哪一样；我 = 正在说话的人"),
                "who": _enum([_SELF, *names], f"{_ROOM}：让谁开；{_ROLE}：改谁的身份；说我就选 {_SELF}"),
                "action": _enum(["look", "on", "off"], "look 问现在谁可以、可不可以、是什么；on 开放、允许、设成；off 关掉、不让"),
                "role": _enum(list(_ROLES), f"{_ROLE} 才填：要改成什么身份"),
            },
            "required": ["what", "who", "action"],
        },
    }


# Asked by letter before the form: on the form, let 小芳 use my room was filled in as the first there was, my location.
RIGHTS = {
    _ROOM: "把我的房间给别人用：让谁开、不让谁开我房间的设备，或问谁能开",
    _USE_OTHER: "我去用别人的房间：我想开他们房间的设备，或问我能不能开",
    _SHARE: "把我的位置给别人看：开放、关掉，或问他们看不看得到我在哪里",
    _SEE_OTHER: "我去看别人的位置：我想看他们在哪里，或问我看得到谁",
    _ROLE: "某个人在家里的身份：主人、家人、保安，要改或只是问",
}


def for_one_right(form: dict[str, Any], what: str) -> dict[str, Any]:
    """The form of allow, as the model is sent it, for one of RIGHTS alone."""
    function = form["function"]
    slots = function["parameters"]["properties"]
    properties = {k: {**v, "enum": [what]} if k == "what" else v for k, v in slots.items() if k != "role" or what == _ROLE}
    return {**form, "function": {**function, "parameters": {**function["parameters"], "properties": properties}}}


def run_notice(backend: Any, args: dict[str, Any]) -> dict[str, Any]:
    if args.get("action") != "change":
        return backend.execute("settings_manage", {"action": "list"})
    wanted = {str(c.get("kind")): c.get("to") for c in args.get("changes") or [] if isinstance(c, dict)}
    changes = [
        (on, kinds) for on, word in ((True, _ON), (False, _OFF)) if (kinds := [k for k in NOTICE_KINDS if wanted.get(NOTICE_LABELS_ZH[k]) == word])
    ]
    if not changes:
        return {"ok": False, "missing": "哪一种通知，要开还是要关"}
    results = [_switch(backend, kinds, on, args.get("where")) for on, kinds in changes]
    done, errors = [r["did"] for r in results if r.get("ok")], [r["error"] for r in results if not r.get("ok")]
    return {"ok": not errors, **({"did": "；".join(done)} if done else {}), **({"error": "；".join(errors)} if errors else {})}


def _switch(backend: Any, kinds: list[str], on: bool, where: Any) -> dict[str, Any]:
    me = _person(backend)
    house = where == _HOUSE and all(k in HOUSE_KINDS for k in kinds)
    if not house and me.role != "owner" and set(kinds) & set(_OWNER_KINDS):
        return {"ok": False, "error": "每周汇报和夜间整理建议只能发给主人，没有改。"}
    if house and me.role != "owner":
        return {"ok": False, "error": "发到群里给全家的通知只有主人能改，没有改。"}
    tool, action = ("access_manage", "set_house_notice") if house else ("settings_manage", "notice")
    result = backend.execute(tool, {"action": action, "kinds": kinds, "on": on})
    return result if result.get("ok") else {"ok": False, "error": str(result.get("error"))}


def run_allow(backend: Any, args: dict[str, Any]) -> dict[str, Any]:
    """The result, or {"change", "read_back"} for what needs a yes first."""
    people, me, what = backend.person_registry, _person(backend), args.get("what")
    on = args.get("action") != "off"
    who = me if args.get("who") in (None, "", _SELF) else people.find_person(args["who"])
    if args.get("action") == "look":
        return backend.execute("settings_manage", {"action": "access", "what": what, "person_id": (who or me).person_id})
    if what == _SEE_OTHER:
        return {"ok": False, "error": "位置只有本人能开放，要对方自己跟管家说，没有改。"}
    if what == _USE_OTHER:
        return {"ok": False, "error": "房间的设备只有房间的主人能开给别人，要房间主人自己跟管家说，没有改。"}
    if what == _SHARE:
        return backend.execute("settings_manage", {"action": "location", "on": on})
    if who is None:
        return {"ok": False, "missing": "是哪一位"}
    if what == _ROOM:
        if who.person_id == me.person_id:
            return {"ok": False, "missing": "让谁开你房间的设备"}
        change = {"action": "room", "person_id": who.person_id, "on": on}
        text = f"{'让' if on else '不再让'}{who.title}开你房间的设备"
    elif what == _ROLE:
        role = _ROLES.get(args.get("role") or "")
        if not role:
            return {"ok": False, "missing": "要改成什么身份"}
        if me.role != "owner":
            return {"ok": False, "error": "只有主人能改身份，没有改。"}
        if who.role == role:
            return {"ok": True, "changed": False, "did": f"{who.title}本来就是{args['role']}"}
        change = {"action": "set_role", "person_id": who.person_id, "role": role}
        text = f"把{who.title}的身份改成{args['role']}"
    else:
        return {"ok": False, "missing": "要改哪一样"}
    return {"change": change, "read_back": text}


class OwnSettings:
    def __init__(self, *, backend: LiveBackend, people: Any, notices: NoticeStore, locations: LocationStore) -> None:
        self.backend = backend
        self.people = people
        self.notices = notices
        self.locations = locations

    def handle(self, args: dict[str, Any]) -> dict[str, Any]:
        """Everything "of the caller" is taken from who is speaking, never from the arguments."""
        me, action = _person(self.backend), args.get("action")
        if me is None or me.role not in ("owner", "family"):
            return {"ok": False, "error": "不能改这些设置。"}
        on = bool(args.get("on"))
        if action == "list":
            return {"ok": True, "notices": self._listed(me)}
        if action == "access":
            return {"ok": True, "now": self._rights(me, args.get("what"), self.people.get_person(str(args.get("person_id") or "")) or me)}
        if action in ("notice", "set_house_notice"):
            if action == "notice" and me.role != "owner" and set(args["kinds"]) & set(_OWNER_KINDS):
                return {"ok": False, "error": "每周汇报和夜间整理建议只能发给主人。"}
            is_on = self.notices.house_enabled if action == "set_house_notice" else lambda k: self.notices.is_enabled(me.person_id, k)
            changed = [k for k in args["kinds"] if is_on(k) != on]
            for kind in changed:
                if action == "set_house_notice":
                    self.notices.set_house_notice(kind, on)
                else:
                    self.notices.set_person_notice(me.person_id, kind, on)
            where = "群里给全家的" if action == "set_house_notice" else "发给你的"
            already = [k for k in args["kinds"] if k not in changed]
            did = "；".join(
                f"{word}：{'、'.join(NOTICE_LABELS_ZH[k] for k in kinds)}"
                for word, kinds in (
                    (f"{'打开了' if on else '关掉了'}{where}通知", changed), (f"{where}通知本来就{'开着' if on else '关着'}", already),
                ) if kinds
            )
            still = [NOTICE_LABELS_ZH[k] for k in args["kinds"] if k in HOUSE_KINDS and self.notices.house_enabled(k)]
            if action == "notice" and not on and still:
                did += f"。群里给全家的「{'、'.join(still)}」没有动，还会照样发{'' if me.role == 'owner' else '，那个只有主人能关'}"
            return {"ok": True, "did": did}
        if action == "location":
            if not self.locations.set_shared(me.person_id, on):
                return {"ok": False, "error": "你的手机位置还没有接上，没有改。"}
            return {"ok": True, "did": f"家里人现在{'看得到' if on else '看不到'}你在哪里了"}
        target = self.people.get_person(str(args.get("person_id") or ""))
        if target is None:
            return {"ok": False, "error": "没有这个人。"}
        if action == "room":
            until = str(args.get("until") or "") if on else ""
            if on:
                self.people.lend_room(target.person_id, me.person_id, until)
            else:
                self.people.take_back_room(target.person_id, me.person_id)
            end = ""
            if until:
                end = f"，到{datetime.fromisoformat(until):%m月%d日 %H:%M}为止"
            return {"ok": True, "did": f"{target.title}现在{'可以' if on else '不可以'}开你房间的设备{end}"}
        if action == "set_role" and args.get("role") in _ROLES.values():
            owners = [p.person_id for p in self.people.list_people() if p.role == "owner"]
            if owners == [target.person_id] and args["role"] != "owner":
                return {"ok": False, "error": "家里至少要有一位主人，没有改。"}
            self.people.update_person(target.person_id, role=args["role"])
            word = next(k for k, v in _ROLES.items() if v == args["role"])
            return {"ok": True, "did": f"{target.title}的身份现在是{word}"}
        return {"ok": False, "error": "不支持这个设置。"}

    def _rights(self, me: Any, what: Any, who: Any) -> str:
        """How it is now, of the one thing that was asked about."""
        others = [p for p in self.people.list_people() if p.person_id != me.person_id and p.role in ("owner", "family")]
        if what in (_SHARE, _SEE_OTHER):  # told together: 家里人看得到我在哪里吗 was taken for the other direction
            seen = "看得到" if self.locations.shared_entity(me.person_id) else "看不到"
            open_to_me = "、".join(p.title for p in others if self.locations.shared_entity(p.person_id))
            return f"家里人现在{seen}你在哪里；{f'开放位置给家里人看的还有：{open_to_me}' if open_to_me else '别人都没有开放位置'}"
        if what == _ROLE:
            word = next((k for k, v in _ROLES.items() if v == who.role), who.role)
            return f"{'你' if who.person_id == me.person_id else who.title}的身份现在是{word}"
        if what == _USE_OTHER:
            if me.role == "owner":
                return "你是屋主，每个人房间的设备你都可以开"
            lent = [(p, me) for p in others if p.person_id in me.room_access or p.default_room and p.default_room == me.default_room]
            return f"你可以开这些人房间的设备：{self._until(lent)}" if lent else "现在没有人开放房间的设备给你"
        may = [(me, p) for p in others if p.role == "owner" or me.person_id in p.room_access or p.default_room and p.default_room == me.default_room]
        return f"除了你，现在可以开你房间设备的有：{self._until(may)}" if may else "除了你，现在没有人可以开你房间的设备"

    def _until(self, loans: list[tuple[Any, Any]]) -> str:
        """The other one of each (whose room, who may use it), and until when where that ends."""
        said = []
        for lender, user in loans:
            end = self.people.room_access_until(user.person_id).get(lender.person_id)
            name = (user if lender.person_id == _person(self.backend).person_id else lender).title
            said.append(f"{name}（屋主，本来就可以）" if user.role == "owner" else f"{name}（到{end:%m月%d日 %H:%M}为止）" if end else name)
        return "、".join(said)

    def _listed(self, me: Any) -> str:
        kinds = [k for k in NOTICE_KINDS if me.role == "owner" or k not in _OWNER_KINDS]
        mine = "；".join(f"{NOTICE_LABELS_ZH[k]}（{'开着' if self.notices.is_enabled(me.person_id, k) else '关着'}）" for k in kinds)
        house = "、".join(NOTICE_LABELS_ZH[k] for k in HOUSE_KINDS if self.notices.house_enabled(k)) or "没有"
        return f"发给你的：{mine}。群里给全家的现在开着：{house}"

    def readback(self, args: dict[str, Any], result: dict[str, Any]) -> bool:
        me, action, on = _person(self.backend), args["action"], bool(args.get("on"))
        if action == "notice":
            return all(self.notices.is_enabled(me.person_id, k) == on for k in args["kinds"])
        if action == "set_house_notice":
            return all(self.notices.house_enabled(k) == on for k in args["kinds"])
        if action == "location":
            return bool(self.locations.shared_entity(me.person_id)) == on
        target = self.people.get_person(args["person_id"])
        return (me.person_id in target.room_access) == on if action == "room" else target.role == args["role"]


def register_own_settings(backend: LiveBackend, service: OwnSettings) -> None:
    backend.people_store = service.people
    # What changes what others get or may do goes through access_manage, which the table gives to the owner alone.
    for tool in ("settings_manage", "access_manage"):
        backend.register(tool, service.handle, read_actions=("list", "access"), readback=service.readback)
