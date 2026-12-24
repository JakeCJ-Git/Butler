"""Own words for things: how the butler calls me, what I call a device, which room is mine, and how long a room is lent.

Like an alias in Home Assistant or a nickname in Alexa, a word of one's own stands beside the name and never replaces it.
https://www.home-assistant.io/voice_control/aliases/
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .agent_home import _KIND_WORDS, _NOT_SAID, _ask, _load_devices, _match_room, _plain, _tick
from .home_devices import can_access_device
from .time_reader import TimeReader, _add, on_the_calendar

_CALL = "改管家对一个人的称呼"
_NICK = "给一个设备起我自己的叫法"
_DROP = "删掉我起过的一个叫法（不要了）"
_LIST = "看我起过哪些叫法"
_ROOM = "哪个人住哪一间房"
_SELF = "对方自己"


def names_tool(backend: Any) -> dict[str, Any]:
    others = [name.partition("（")[2].rstrip("）") or name for pid, name in backend.relay.recipients() if pid != "family_group"]
    return {
        "name": "names",
        "description": "对方给自己定的事：管家怎么称呼对方、对方给设备起的叫法、对方住哪一间房。",
        "input_schema": {
            "type": "object",
            "properties": {
                "what": {"type": "string", "enum": [_CALL, _NICK, _DROP, _LIST, _ROOM], "description": "对方要做的是哪一样"},
                "who": {"type": "string", "enum": [_SELF, *others], "description": f"改的是哪个人：叫「我」什么、「我」住哪就选 {_SELF}，说到别人的名字就选那个人"},
                "name": {"type": "string", "description": "新的称呼、起的那个叫法，或住的那间房，从原话里一字不差抄下来；这次没有就写 没说"},
                "device": {"type": "string", "description": f"{_NICK} 才填：原本是哪个设备，从原话里照抄"},
            },
            "required": ["what", "who", "name"],
        },
    }


def _missing(what: str) -> dict[str, Any]:
    return {"ok": False, "missing": what}


def _refused(why: str) -> dict[str, Any]:
    return {"ok": False, "error": f"{why}，没有改。"}


def run_names(backend: Any, fill: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Whose it is comes from who is speaking, never from the arguments."""
    registry, people = backend.person_registry, getattr(backend, "people_store", None)
    me = registry.find_person(backend.caller) if registry is not None else None
    if me is None or me.role not in ("owner", "family") or people is None:
        return _refused("不能改这些")
    what, name = args.get("what"), str(args.get("name") or "").strip()
    name = "" if name == _NOT_SAID else name
    if what in (_CALL, _ROOM) and args.get("who") not in (None, "", _SELF, backend.caller):
        return _refused("别人的称呼和房间，要本人自己跟管家说")
    if what == _CALL:
        if not name:
            return _missing("要怎么称呼")
        people.update_person(me.person_id, address=name)
        return {"ok": True, "did": f"以后称呼你「{name}」"}
    store = getattr(backend, "device_store", None)
    if store is None or fill is None:
        return _refused("家里还没有接上设备")
    if what == _ROOM:
        return _move(backend, fill, people, me, store, name)
    mine = store.nicknames(me.person_id)
    there = {d.entity_id: d for d in store.list_devices()}
    if what == _LIST:
        listed = "；".join(f"「{word}」是{there[eid].name}" for word, eid in mine.items() if eid in there)
        return {"ok": True, "nicknames": listed or "还没有起过"}
    if not name:
        return _missing("叫法是什么")
    old = next((word for word in mine if _plain(word) == _plain(name)), None)
    if what == _DROP:
        if old is None:
            return _refused(f"没有「{name}」这个叫法")
        store.set_nickname(me.person_id, old, "")
        return {"ok": True, "did": f"不再用「{old}」这个叫法了"}
    return _nickname(backend, fill, me, store, there, name, str(args.get("device") or "").strip())


def _nickname(backend: Any, fill: Any, me: Any, store: Any, there: dict[str, Any], name: str, words: str) -> dict[str, Any]:
    if not words:
        return _missing("是哪个设备")
    reachable, _, closed = _load_devices(backend)
    pool = [*reachable, *closed]
    # The same steps as an order: its own names first, then chosen on the real list.
    hits = [d for d in pool if _plain(words) in {_plain(n) for n in (d.get("name"), *(d.get("aliases") or ()))}]
    if not hits:
        picked = _tick(fill, [{**d, "seen_room": d.get("seen_room") or d.get("room")} for d in pool], [words])
        hits = [d for d in pool if d["name"] in picked]
    if not hits:
        return _refused(f"家里没有「{words}」这个设备")
    if len(hits) > 1:
        return _missing(f"是哪一个：{'、'.join(str(d['name']) for d in hits)}")
    device = there.get(hits[0]["entity_id"])
    if device is None or not can_access_device(me, device):
        return _refused(f"{hits[0]['name']}你不能用")
    taken = {_plain(n): d for d in there.values() for n in (d.name, *d.aliases)}
    if (other := taken.get(_plain(name))) is not None and other.entity_id != device.entity_id:
        return _refused(f"「{name}」已经是{other.name}的名字")
    if _plain(name) in _KIND_WORDS or any(_plain(name) == _plain(d.room) for d in there.values()):
        return _refused(f"「{name}」是一类设备或一个房间的名字")
    store.set_nickname(me.person_id, name, device.entity_id)
    return {"ok": True, "did": f"以后你说「{name}」就是{device.name}"}


def _move(backend: Any, fill: Any, people: Any, me: Any, store: Any, words: str) -> dict[str, Any]:
    if not words:
        return _missing("是哪一间房")
    reachable, _, closed = _load_devices(backend)
    pool = [*reachable, *closed]
    rooms = list(dict.fromkeys(str(d["room"]) for d in _match_room(backend, pool, words)))
    if len(rooms) != 1:
        every = list(dict.fromkeys(str(d["room"]) for d in pool if d.get("room")))
        system = f"下面的话指的是哪个房间？都不是就选 {_NOT_SAID}。房间：{'、'.join(every)}"
        rooms = [r for r in [_ask(fill, system, words, {"room": {"type": "string", "enum": [*every, _NOT_SAID]}}).get("room")] if r in every]
    if not rooms:
        return _refused(f"没有「{words}」这个房间")
    room = rooms[0]
    # Who lives in a room may use what is personal in it, so moving in must not give anything new.
    if not all(can_access_device(me, d) for d in store.list_devices() if d.room == room):
        return _refused(f"{room}里有别人的设备，要主人先让你开")
    people.update_person(me.person_id, default_room=room)
    return {"ok": True, "did": f"以后{room}是你的房间"}


def lent_until(times: TimeReader, said: str, now: datetime) -> datetime | None:
    """When a lent room is to end, from the whole sentence; None when no time was said."""
    form = {name: value for name, value in times._form("lend", said).items() if value not in (None, "", {})}
    length = form.pop("做多久", None)
    form = {name.removeprefix("到"): value for name, value in form.items() if name.startswith("到")}
    if length and not form:
        return _add(now, length).replace(microsecond=0)
    spoken = on_the_calendar(form, now) if form else None
    if spoken is None:
        return None
    end = (spoken.end or spoken.start) + timedelta(days=1) if spoken.whole_days else spoken.start
    return end.replace(tzinfo=now.tzinfo)
