"""The orders of exams.devices once more, and some about other rooms, in an invented home of about eighty devices.

Twenty devices fit into any list; a real home with smart lamps in every ceiling has several times that, with the same
names again in every room (窗口左边射灯, 门口射灯). What is checked is which devices were switched, never the wording.

Usage: python -m exams.bighome [case numbers]
"""

from __future__ import annotations

from typing import Any

from butler.home_devices import HomeDeviceRecord
from exams.devices import CASES as SMALL
from exams.devices import _OWN, _SHARED, _room, off, run
from exams.talk import devices

# room, what it is also called, its lamps; the key is the entity
_LAMPS: tuple[tuple[str, str, tuple[str, ...], dict[str, str]], ...] = (
    ("garage", "车库", ("停车的地方",), {"out_left": "外面左边射灯", "out_right": "外面右边射灯", "in_left": "里面左边射灯", "in_right": "里面右边射灯"}),
    ("guest", "客房", ("楼下客房",), {"window": "窗口左边射灯", "door": "门边射灯", "strip": "靠窗灯条"}),
    ("laundry", "洗衣间", (), {"strip": "洗衣间灯条"}),
    ("stairs", "楼梯间", (), {"spot": "楼梯间射灯", "strip": "楼梯间灯条"}),
    ("dining", "餐厅", ("饭厅",), {**{f"walk{i}": f"走道射灯{i}" for i in range(1, 7)}, "board": "餐边柜上面射灯", "island": "岛台射灯", "table": "餐桌吊灯"}),
    ("back", "后厨", ("湿厨房",), {
        "fridge": "冰箱上面射灯", "sink_left": "水槽左边射灯", "sink_right": "水槽右边射灯", "slide_left": "推拉门左边射灯",
        "slide_right": "推拉门右边射灯", **{f"down{i}": f"筒灯{i}" for i in range(1, 9)},
    }),
    ("east", "东卧", ("东边房间",), {"desk": "书桌上面射灯", "bed": "床前面射灯", "door": "门口射灯", "ac": "冷气左边射灯", "strip": "灯条"}),
    ("east_bath", "东卧浴室", (), {"mirror": "镜子上面射灯", "shower": "洗澡区射灯", "door": "门口上面射灯"}),
    ("roof", "天台", ("顶楼",), {
        "front_left": "前面左边射灯", "front_right": "前面右边射灯", "back_left": "后面左边射灯", "back_right": "后面右边射灯",
    }),
    ("small", "小客厅", (), {"strip": "小客厅灯条", "spot": "小客厅射灯", "track1": "轨道灯1", "track2": "轨道灯2"}),
)
_FANS = (("guest", "客房", "客房风扇"), ("dining", "餐厅", "餐厅风扇"), ("back", "后厨", "后厨风扇"), ("east_bath", "东卧浴室", "抽风机"))
_COOLERS = (("guest", "客房"), ("dining", "餐厅"), ("east", "东卧"), ("small", "小客厅"))


def _house() -> tuple[tuple[HomeDeviceRecord, dict[str, Any]], ...]:
    out: list[tuple[HomeDeviceRecord, dict[str, Any]]] = []

    def add(eid: str, name: str, room: str, aliases: tuple[str, ...], state: str, shown_as: str = "", **attributes: Any) -> None:
        record = HomeDeviceRecord(eid, eid.split(".")[0], name, (), room, "shared", "", aliases, shown_as)
        out.append((record, {"entity_id": eid, "state": state, "attributes": {"friendly_name": name, **attributes}}))

    called = {key: aliases for key, _, aliases, _ in _LAMPS}
    for key, room, aliases, lamps in _LAMPS:
        for lamp, name in lamps.items():
            add(f"light.{key}_{lamp}", name, room, aliases, "on", supported_color_modes=["color_temp"])
    for key, room, name in _FANS:
        add(f"switch.{key}_fan", name, room, called[key], "on", "fan")
    for key, room in _COOLERS:
        add(
            f"climate.{key}_ac", "冷气", room, called[key], "cool", hvac_modes=["off", "cool", "dry"], temperature=25, current_temperature=27,
            fan_modes=["auto", "low", "medium", "high"], fan_mode="low", min_temp=16, max_temp=30, preset_modes=["none", "boost", "eco", "sleep"], preset_mode="none",
        )
    return tuple(out)


HOUSE = _house()


def lamps(key: str, *leave: str) -> tuple[str, ...]:
    return tuple(f"light__{key}_{lamp}" for k, _, _, all_ in _LAMPS if k == key for lamp in all_ if lamp not in leave)


_EVERY = tuple(e for key, _, _, _ in _LAMPS for e in lamps(key))
# With this many rooms the whole home is more, and "both" no longer says which.
_CHANGED = {23: devices(**{n: "off" for n in (*_OWN, *_SHARED, *_EVERY, "light__north_lamp")}, light__balcony_lamp="unavailable")}
_LEFT_OUT = {45}

CASES: list[tuple[Any, ...]] = [
    *((group, turns, _CHANGED.get(i, check), *rest) for i, (group, turns, check, *rest) in enumerate(SMALL, 1) if i not in _LEFT_OUT),
    ("elsewhere", ("车库的灯全部关掉",), off(*lamps("garage"))),
    ("elsewhere", ("关掉车库外面的两盏灯",), off("light__garage_out_left", "light__garage_out_right")),
    ("elsewhere", ("关掉客房窗口左边的射灯",), off("light__guest_window")),
    ("elsewhere", ("关餐厅走道的射灯",), off(*(f"light__dining_walk{i}" for i in range(1, 7)))),
    ("elsewhere", ("turn off the dining room fan",), devices(switch__dining_fan="off")),
    ("elsewhere", ("后厨冰箱上面那盏关掉",), off("light__back_fridge")),
    ("elsewhere", ("东卧的灯关掉，留书桌上面那盏",), off(*lamps("east", "desk"))),
    ("elsewhere", ("tutup semua lampu di garaj",), off(*lamps("garage"))),
    ("elsewhere", ("关掉东卧浴室的抽风机",), devices(switch__east_bath_fan="off")),
    ("elsewhere", ("餐厅冷气调到24度",), devices(climate__dining_ac=("temperature", 24))),
    ("elsewhere", ("走道射灯3关掉",), off("light__dining_walk3")),
    ("elsewhere", ("后厨和洗衣间的灯都关掉",), off(*lamps("back"), *lamps("laundry"))),
    ("elsewhere", ("客房的风扇和灯都关掉",), off(*lamps("guest"), switch__guest_fan="off")),
    ("elsewhere", ("饭厅冷气太冷了，关掉",), devices(climate__dining_ac="off")),
    # Front, back, left and right are part of the name (the owner, 2026-12-24).
    ("position", ("天台前面的灯关掉",), off("light__roof_front_left", "light__roof_front_right")),
    ("position", ("关掉天台后面左边那盏",), off("light__roof_back_left")),
    ("position", ("天台右边的两盏灯关掉",), off("light__roof_front_right", "light__roof_back_right")),
    ("position", ("天台的灯都关，留后面的",), off("light__roof_front_left", "light__roof_front_right")),
    ("position", ("turn off the back lights on the roof",), off("light__roof_back_left", "light__roof_back_right")),
    ("position", ("车库里面的灯关掉",), off("light__garage_in_left", "light__garage_in_right")),
    # Only one in the whole home, and it is not in the speaker's own room.
    ("only one", ("关掉窗口左边的射灯",), off("light__guest_window")),
    ("only one", ("关掉抽风机",), devices(switch__east_bath_fan="off")),
]


if __name__ == "__main__":
    run(CASES, HOUSE)
