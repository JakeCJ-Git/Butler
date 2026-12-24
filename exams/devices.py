"""Orders about devices in an invented home where the speaker's own room has seven lamps.

What is checked is which devices were switched and which were left alone, never the wording.

Usage: python -m exams.devices [case numbers, e.g. 1-12 30]
"""

from __future__ import annotations

import copy
import sys
import time
from typing import Any

from butler.home_devices import HomeDeviceRecord
from exams.schedule_talk import _make_world, _pick_cases
from exams.talk import both, devices, looked

_LAMPS = {"strip": "灯带", "bed": "床头灯", "door": "门口灯", "ceiling": "吸顶灯", "left": "左边书桌灯", "right": "右边书桌灯"}
_OWN = (*(f"light__my_{key}" for key in _LAMPS), "light__study_desk")
_SHARED = ("light__hall_ceiling", "light__hall_strip", "light__kitchen_strip", "light__up_guest", "light__up_hall")


def _room(state: str) -> tuple[tuple[HomeDeviceRecord, dict[str, Any]], ...]:
    def one(eid: str, name: str, now: str, **attributes: Any) -> tuple[HomeDeviceRecord, dict[str, Any]]:
        return (
            HomeDeviceRecord(eid, eid.split(".")[0], name, (), "书房", "personal", "p_owner"),
            {"entity_id": eid, "state": now, "attributes": {"friendly_name": name, **attributes}},
        )

    return (*(one(f"light.my_{key}", name, state, supported_color_modes=["onoff"]) for key, name in _LAMPS.items()), one("fan.my_fan", "风扇", "on"))


def which_one(*rooms: str) -> Any:
    """Nothing was switched yet, and the person was asked which of them, with the choices named."""

    def check(world: Any, traces: list[Any]) -> str | None:
        answer = traces[0].final_output
        return None if all(room in answer for room in rooms) else f"did not name {rooms}"

    return check


def off(*names: str, **more: Any) -> Any:
    return devices(**{n: "off" for n in names}, **more)


def only(*kept: str, **more: Any) -> Any:
    """The lamps to keep are on at the end, whether they were left alone or switched on once more."""
    return devices(**{n: "on" if n in kept else "off" for n in _OWN}, **more)


# group, turns, check, who speaks (阿明 if left out), lamps at the start (on if left out)
CASES: list[tuple[Any, ...]] = [
    ("except", ("关掉所有的灯，除了灯带",), only("light__my_strip")),
    ("except", ("只留门口灯，其他灯关掉",), only("light__my_door")),
    ("except", ("我要睡了，留床头灯就好，别的灯都关",), only("light__my_bed")),
    ("except", ("除了床头灯和门口灯，其他灯全部关掉",), only("light__my_bed", "light__my_door")),
    ("except", ("灯和风扇都关，灯带留着",), only("light__my_strip", fan__my_fan="off")),
    ("except", ("turn off all the lights except the door light",), only("light__my_door")),
    ("except", ("tutup semua lampu kecuali lampu katil",), only("light__my_bed")),
    ("except", ("大厅的灯都打开，灯带不要",), devices(light__hall_ceiling="on")),
    ("some", ("关灯带",), off("light__my_strip")),
    ("some", ("把左边书桌的灯关掉",), off("light__my_left")),
    ("some", ("关掉书桌左右两盏灯",), off("light__my_left", "light__my_right")),
    ("some", ("关灯带和门口灯",), off("light__my_strip", "light__my_door")),
    ("some", ("关灯带风扇一起关",), off("light__my_strip", fan__my_fan="off")),
    ("some", ("开吸顶灯，风扇关掉",), devices(light__my_ceiling="on", fan__my_fan="off"), "阿明", "off"),
    ("some", ("switch off the light strip and the bed lamp",), off("light__my_strip", "light__my_bed")),
    ("room", ("关灯",), off(*_OWN)),
    ("room", ("我房间的灯全部关掉",), off(*_OWN)),
    ("room", ("关掉大厅的灯",), off("light__hall_ceiling", "light__hall_strip")),
    ("room", ("关掉小芳房间的灯",), off("light__north_lamp")),
    ("room", ("关掉阿明房间的灯",), devices(), "小芳"),
    ("room", ("关冷气",), devices(climate__north_ac="off"), "小芳"),
    ("room", ("楼上的灯都关掉",), off("light__up_guest", "light__up_hall")),
    ("room", ("全家的灯都关掉",), off(*_OWN, *_SHARED, "light__north_lamp", light__balcony_lamp="unavailable")),
    ("heard", ("管灯带",), off("light__my_strip")),
    ("heard", ("关床透灯",), off("light__my_bed")),
    ("heard", ("关门扣灯",), off("light__my_door")),
    ("heard", ("管我房间风扇",), devices(fan__my_fan="off")),
    ("set", ("冷气23度，风速最大",), both(devices(climate__north_ac=("temperature", 23)), devices(climate__north_ac=("fan_mode", "high"))), "小芳"),
    ("set", ("太冷了，冷气调高两度",), devices(climate__north_ac=("temperature", 26)), "小芳"),
    ("set", ("冷气调到45度",), devices(climate__north_ac=("temperature", 24)), "小芳"),
    ("set", ("冷气风速中",), devices(climate__north_ac=("fan_mode", "medium")), "小芳"),
    ("absent", ("关鱼缸灯",), devices()),
    ("absent", ("关掉洗衣机",), devices()),
    ("absent", ("把厨房的风扇打开",), devices()),
    ("look", ("灯带开着吗",), both(devices(), looked("home_look"))),
    ("look", ("大厅还有哪些灯开着",), both(devices(), looked("home_look"))),
    ("follow", ("关灯带", "再开回来"), devices(light__my_strip="on")),
    ("follow", ("关门口灯", "床头灯也是"), off("light__my_door", "light__my_bed")),
    ("room", ("tutup lampu",), off(*_OWN)),
    ("room", ("switch off everything in my room",), off(*_OWN, fan__my_fan="off")),
    ("room", ("楼上除了走廊的灯，其他都关掉",), off("light__up_guest")),
    ("except", ("我房间的电器全部关掉，风扇留着",), only(fan__my_fan="on")),
    # Her own room has no light strip; the hall has the only one that is called so (the kitchen's is just 厨房灯).
    ("unsure", ("开灯带",), devices(light__hall_strip="on"), "小芳"),
    ("unsure", ("开灯带", "大厅的"), devices(light__hall_strip="on"), "小芳"),
    ("unsure", ("开灯带", "我的床头灯也开"), devices(light__hall_strip="on", light__north_lamp="on"), "小芳"),
    ("unsure", ("把那个关掉",), devices()),
]


def run(cases: list[tuple[Any, ...]], house: tuple[Any, ...] = (), own: Any = _room) -> None:
    """`house` is what the home has besides the speaker's own room, `own` what is in that room."""
    url, model, _ = _pick_cases([a for a in sys.argv[1:] if not a.replace("-", "").isdigit()])
    nums: list[int] = []
    for arg in sys.argv[1:]:
        if arg.replace("-", "").isdigit():
            first, _, last = arg.partition("-")
            nums += range(int(first), int(last or first) + 1)
    nums = nums or list(range(1, len(cases) + 1))
    per_group: dict[str, list[int]] = {}
    ok, spent, started = 0, [], time.monotonic()
    for idx in nums:
        group, turns, check, *rest = cases[idx - 1]
        world = _make_world(url, model, (*own(rest[1] if len(rest) > 1 else "on"), *copy.deepcopy(house)))  # switching changes the states
        traces = []
        try:
            for turn in turns:
                began = time.monotonic()
                traces.append(world.ctrl.run(turn, caller=rest[0] if rest else "阿明", chat_type="dm"))
                spent.append(time.monotonic() - began)
            err = check(world, traces) or (f"sent {world.phone.sent}" if world.phone.sent else None)
        finally:
            world.close()
        ok += err is None
        score = per_group.setdefault(group, [0, 0])
        score[0] += err is None
        score[1] += 1
        print(f"{'OK ' if err is None else 'BAD'} [{idx:02d}] {group}" + (f" -> {err}" if err else ""))
        for turn, tr in zip(turns, traces):
            print(f"      {turn} | {[(tc['tool'], tc['args']) for tc in tr.tool_calls]} | {tr.final_output}", flush=True)
    print(f"{ok} / {len(nums)}  {per_group}  {sum(spent) / len(spent):.1f}s a message, {time.monotonic() - started:.0f}s")
    raise SystemExit(ok != len(nums))


if __name__ == "__main__":
    run(CASES)
