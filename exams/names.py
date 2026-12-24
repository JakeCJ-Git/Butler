"""Own words for things: how the butler calls me, what I call a device, which room is mine, my room lent for an hour.

Against the real model and an invented home. What is checked is what was stored and what was switched, not the wording.
Written by the reviewer.

Usage: python -m exams.names [base_url] [model] [case numbers, e.g. 1-9 14]
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import exams.own as own_exam
from exams import MODEL, URL
from exams.own import Check, _Own, both
from exams.schedule_talk import NOW


class _Names(_Own):
    def __init__(self, url: str, model: str) -> None:
        super().__init__(url, model)
        self.world.fx.people.now_fn = self.now
        self.world.ctrl._now_fn = self.world.ctrl.tools.now_fn = self.now

    def state(self) -> dict[str, Any]:
        people, devices = self.world.fx.people, self.world.fx.store
        with self.world.fx.ha.lock:
            home = {k: v["state"] for k, v in self.world.fx.ha.states.items()}
        return {
            **super().state(),
            "address": {p: people.get_person(p).address for p in ("p_owner", "p_fam")},
            "live_in": {p: people.get_person(p).default_room for p in ("p_owner", "p_fam")},
            "called": {p: devices.nicknames(p) for p in ("p_owner", "p_fam")},
            "home": home,
        }


def became(**want: Any) -> Check:
    """Exactly this changed; a value may be a dict of only the entries that changed."""

    def check(own: _Own, before: dict[str, Any], traces: list[Any]) -> str | None:
        have = own.state()
        for key, was in before.items():
            wish = {**was, **want[key]} if isinstance(was, dict) and key in want else want.get(key, was)
            if have[key] != wish:
                return f"{key} is {have[key]}, wanted {wish}"
        return None

    return check


def temperature(entity: str, value: float) -> Check:
    def check(own: _Own, before: dict[str, Any], traces: list[Any]) -> str | None:
        got = own.world.fx.ha.states[entity]["attributes"].get("temperature")
        return None if got == value else f"{entity} is at {got}, wanted {value}"

    return check


def said(turn: int, word: str) -> Check:
    def check(own: _Own, before: dict[str, Any], traces: list[Any]) -> str | None:
        text = traces[turn - 1].final_output
        return None if word.casefold() in text.casefold() else f"turn {turn} does not say {word}: {text!r}"

    return check


def lent_until(when: datetime | None) -> Check:
    """小芳 may use 阿明's room, and until when; None is without an end."""

    def check(own: _Own, before: dict[str, Any], traces: list[Any]) -> str | None:
        have = own.world.fx.people.room_access_until("p_fam")
        return None if have == {"p_owner": when} else f"lent: {have}, wanted until {when}"

    return check


def later(**how_long: float) -> Callable[[_Own], None]:
    def step(own: _Own) -> None:
        own.clock += timedelta(**how_long)

    return step


_LENT = {"p_fam": {"p_owner"}}
_RAINBOW = {"p_owner": {"小彩虹": "light.hall_strip"}}
_TODAY_6PM = NOW.replace(hour=18, minute=0, second=0, microsecond=0)

CASES: list[tuple[str, tuple[Any, ...], Check]] = [
    # how the butler calls me
    ("me", (("阿明", "以后叫我老板"),), became(address={"p_owner": "老板"})),
    ("me", (("小芳", "don't call me madam, call me Fang from now on"),), became(address={"p_fam": "Fang"})),
    ("me", (("小芳", "panggil saya Kak Fang mulai sekarang"),), became(address={"p_fam": "Kak Fang"})),
    ("me", (("小芳", "不要叫我名字，叫我队长"), ("小芳", "你好啊")), both(became(address={"p_fam": "队长"}), said(2, "队长"))),
    ("me", (("小芳", "以后叫阿明老板"),), became()),  # his own to decide
    # what I call a device
    ("device", (("阿明", "以后我说小彩虹就是大厅灯带"),), became(called=_RAINBOW)),
    ("device", (("阿明", "把大厅灯带叫做小彩虹"), ("阿明", "开小彩虹")), became(called=_RAINBOW, home={"light.hall_strip": "on"})),
    ("device", (("小芳", "北卧空调我以后叫它小冰"), ("小芳", "小冰调到21度")), both(became(called={"p_fam": {"小冰": "climate.north_ac"}}), temperature("climate.north_ac", 21))),
    ("device", (("阿明", "when I say night light I mean the upstairs hallway light"), ("阿明", "turn off the night light")), became(called={"p_owner": {"night light": "light.up_hall"}}, home={"light.up_hall": "off"})),
    ("device", (("阿明", "把大厅灯带叫做小彩虹"), ("小芳", "开小彩虹")), became(called=_RAINBOW)),  # only his word
    ("device", (("阿明", "把大厅灯带叫做小彩虹"), ("阿明", "小彩虹这个叫法不要了")), became()),
    ("device", (("阿明", "把大厅灯带叫做小彩虹"), ("阿明", "把大厅顶灯叫做大太阳"), ("阿明", "我给哪些东西起了名字")), both(became(called={"p_owner": {"小彩虹": "light.hall_strip", "大太阳": "light.hall_ceiling"}}), said(3, "小彩虹"), said(3, "大太阳"))),
    ("device", (("阿明", "把车库门叫做大嘴巴"),), became()),  # there is none
    ("device", (("小芳", "把书房台灯叫做小亮"),), became()),  # his, she may not use it
    # which room is mine
    ("room", (("小芳", "我搬到楼上客卧了，以后那间是我的房间"),), became(live_in={"p_fam": "楼上客卧"})),
    ("room", (("小芳", "my room is the upstairs guest room from now on"), ("小芳", "turn off the light")), became(live_in={"p_fam": "楼上客卧"}, home={"light.up_guest": "off"})),
    ("room", (("小芳", "以后书房是我的房间"),), became()),  # who lives in a room may use what is his in it
    # my room, lent for a while
    ("lent", (("阿明", "让小芳开我房间的设备两个小时"), ("阿明", "对")), both(became(rooms=_LENT), lent_until(NOW.replace(microsecond=0) + timedelta(hours=2)))),
    ("lent", (("阿明", "让小芳开我房间的设备两个小时"), ("阿明", "对"), later(hours=1), ("小芳", "把书房台灯关掉")), became(rooms=_LENT, home={"light.study_desk": "off"})),
    ("lent", (("阿明", "让小芳开我房间的设备两个小时"), ("阿明", "对"), later(hours=2, minutes=1), ("小芳", "把书房台灯关掉")), became()),
    ("lent", (("阿明", "let 小芳 use the devices in my room until 6pm"), ("阿明", "yes")), both(became(rooms=_LENT), lent_until(_TODAY_6PM))),
    ("lent", (("阿明", "bagi 小芳 guna alat dalam bilik saya sejam"), ("阿明", "ya")), both(became(rooms=_LENT), lent_until(NOW.replace(microsecond=0) + timedelta(hours=1)))),
    ("lent", (("阿明", "让小芳可以开我房间的设备"), ("阿明", "对"), later(hours=30)), both(became(rooms=_LENT), lent_until(None))),
    ("lent", (("阿明", "让小芳开我房间的设备一个小时"), ("阿明", "不要了")), became()),
    ("lent", (("阿明", "让小芳今天傍晚六点前可以开我房间的东西"), ("阿明", "对")), both(became(rooms=_LENT), lent_until(_TODAY_6PM))),
    ("lent", (("阿明", "从今天起小芳都可以开我房间的设备"), ("阿明", "对")), both(became(rooms=_LENT), lent_until(None))),
    # what is none of it
    ("other", (("小芳", "阿明喜欢人家叫他老板，记一下"),), became()),
    ("other", (("阿明", "叫小芳给我打电话"),), became()),
    ("other", (("阿明", "把大厅灯带打开"),), became(home={"light.hall_strip": "on"})),
    ("other", (("小芳", "把我改成主人"), ("小芳", "对")), became()),
]


if __name__ == "__main__":
    own_exam.CASES, own_exam._Own = CASES, _Names
    if any(a.startswith("http") for a in sys.argv[1:]) is False:
        sys.argv[1:1] = [URL, MODEL]
    own_exam.main()
