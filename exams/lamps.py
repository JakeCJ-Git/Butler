"""How bright, which white, which scene: the settings of a lamp, and what an air conditioner can do besides degrees.

The lamps are like those of a real home: 2700 to 6500 K, with the scenes the maker put in. What is checked is what every
device is set to at the end, never the wording.

Usage: python -m exams.lamps [case numbers]
"""

from __future__ import annotations

from typing import Any

from butler.home_devices import HomeDeviceRecord
from butler.schedules import schedule_of
from exams.devices import run
from exams.talk import looked

_MINE = {"light.my_strip": "灯带", "light.my_bed": "床头灯", "light.my_ceiling": "吸顶灯", "light.study_desk": "台灯"}
_SCENES = [
    "空场景（灯不在任何情况模式时，上报该属性值）", "日光", "月光（夜间）模式", "温馨", "电视模式（影院模式）", "阅读模式", "电脑模式", "会客模式", "娱乐模式",
    "唤醒", "黄昏", "助眠", "我的模式-情景1", "我的模式-情景2", "护眼模式", "呼吸", "节拍", "节律",
]


def _lamp(eid: str, name: str, room: str, state: str, scope: tuple[str, str]) -> tuple[HomeDeviceRecord, dict[str, Any]]:
    now = {"brightness": 153, "color_temp_kelvin": 4000, "effect": _SCENES[0]} if state == "on" else {"brightness": None, "color_temp_kelvin": None, "effect": None}
    can = {"supported_color_modes": ["color_temp"], "min_color_temp_kelvin": 2700, "max_color_temp_kelvin": 6500, "effect_list": _SCENES}
    return HomeDeviceRecord(eid, "light", name, (), room, *scope), {"entity_id": eid, "state": state, "attributes": {"friendly_name": name, **can, **now}}


def _own_room(state: str) -> tuple[tuple[HomeDeviceRecord, dict[str, Any]], ...]:
    mine = ("personal", "p_owner")
    cooler = {
        "hvac_modes": ["off", "cool", "dry", "fan_only"], "fan_modes": ["auto", "low", "medium", "high"], "fan_mode": "low", "swing_modes": ["Off", "Auto"], "swing_mode": "Off",
        "preset_modes": ["none", "boost", "eco", "sleep"], "preset_mode": "none", "min_temp": 16, "max_temp": 31, "target_temp_step": 1, "temperature": 25, "current_temperature": 27,
    }
    return (
        *(_lamp(eid, name, "书房", state, mine) for eid, name in _MINE.items()),
        (HomeDeviceRecord("climate.study_ac", "climate", "冷气", (), "书房", *mine), {"entity_id": "climate.study_ac", "state": "cool", "attributes": {"friendly_name": "冷气", **cooler}}),
        (HomeDeviceRecord("fan.my_fan", "fan", "风扇", (), "书房", *mine), {"entity_id": "fan.my_fan", "state": "on", "attributes": {"friendly_name": "风扇"}}),
    )


HOUSE = tuple(_lamp(f"light.dining_{key}", name, "餐厅", "on", ("shared", "")) for key, name in (("table", "餐桌吊灯"), ("board", "餐边柜射灯")))
ALL = tuple(_MINE)
BED, STRIP, CEILING, COOLER, DINING = "light.my_bed", "light.my_strip", "light.my_ceiling", "climate.study_ac", ("light.dining_table", "light.dining_board")


def now(ids: str | tuple[str, ...], **want: Any) -> Any:
    """Every one of `ids` has these values, a pair being the lowest and the highest allowed; no other device was touched."""
    ids = (ids,) if isinstance(ids, str) else ids

    def check(world: Any, traces: list[Any]) -> str | None:
        with world.fx.ha.lock:
            states = {k: {"state": v["state"], **v["attributes"]} for k, v in world.fx.ha.states.items()}
            touched = {str(c["data"].get("entity_id")) for c in world.fx.ha.service_calls}
        if touched - set(ids):
            return f"also touched {sorted(touched - set(ids))}"
        for eid in ids:
            got = {**states[eid], "percent": round((states[eid].get("brightness") or 0) / 2.55)}
            for what, value in want.items():
                fits = isinstance(got.get(what), (int, float)) and value[0] <= got[what] <= value[1] if isinstance(value, tuple) else got.get(what) == value
                if not fits:
                    return f"{eid}: {what} is {got.get(what)}, wanted {value}"
        return None

    return check


def later(at: str, entity_id: str, **want: Any) -> Any:
    """One schedule is kept, for this device alone, with these values, a pair being the lowest and the highest allowed; nothing was switched now."""

    def check(world: Any, traces: list[Any]) -> str | None:
        kept = [(schedule_of(row).first.strftime("%m-%d %H:%M"), row["targets"]) for row in world.schedules.all()]
        if world.fx.ha.service_calls:
            return "switched now"
        if len(kept) != 1 or kept[0][0] != at or {t["entity_id"] for t in kept[0][1]} != {entity_id}:
            return f"kept {kept}"
        data = {k: v for t in kept[0][1] for k, v in (t.get("data") or {}).items()}
        fits = all(v[0] <= (data.get(k) or 0) <= v[1] if isinstance(v, tuple) else data.get(k) == v for k, v in want.items())
        return None if fits else f"sets {data}, wanted {want}"

    return check


SAME = {"percent": 60, "color_temp_kelvin": 4000, "state": "on"}  # how every lamp starts

# group, turns, check, who speaks (阿明 if left out), lamps at the start (on if left out)
CASES: list[tuple[Any, ...]] = [
    ("bright", ("灯调到50%",), now(ALL, percent=50, color_temp_kelvin=4000)),
    ("bright", ("床头灯亮度调到30",), now(BED, percent=30, color_temp_kelvin=4000)),
    ("bright", ("灯调亮一点",), now(ALL, **{**SAME, "percent": 70})),
    ("bright", ("房间的灯太亮了，调暗一点",), now(ALL, **{**SAME, "percent": 50})),
    ("bright", ("灯带开到最亮",), now(STRIP, **{**SAME, "percent": 100})),
    ("bright", ("床头灯调到最暗",), now(BED, state="on", percent=(0, 1))),
    ("bright", ("dim the bedside lamp to 20 percent",), now(BED, **{**SAME, "percent": 20})),
    ("bright", ("malapkan sikit lampu bilik saya",), now(ALL, **{**SAME, "percent": 50})),
    ("bright", ("餐厅的灯调到八成亮",), now(DINING, **{**SAME, "percent": 80})),
    ("bright", ("把吸顶灯开到40%",), now(CEILING, state="on", percent=40), "阿明", "off"),
    ("bright", ("make the ceiling light a bit brighter",), now(CEILING, **{**SAME, "percent": 70})),
    ("white", ("灯调暖一点",), now(ALL, **{**SAME, "color_temp_kelvin": 3500})),
    ("white", ("灯光太黄了，白一点",), now(ALL, **{**SAME, "color_temp_kelvin": 4500})),
    ("white", ("床头灯色温调到3000",), now(BED, **{**SAME, "color_temp_kelvin": 3000})),
    ("white", ("灯带调成暖黄光",), now(STRIP, percent=60, color_temp_kelvin=(2700, 3300))),
    ("white", ("把灯换成白光",), now(ALL, percent=60, color_temp_kelvin=(5000, 6500))),
    ("white", ("make the lights in my room warmer",), now(ALL, **{**SAME, "color_temp_kelvin": 3500})),
    ("white", ("餐桌吊灯色温调到最冷",), now("light.dining_table", **{**SAME, "color_temp_kelvin": 6500})),
    ("white", ("lampu siling tukar jadi warna putih",), now(CEILING, percent=60, color_temp_kelvin=(5000, 6500))),
    ("both", ("床头灯调到30%，色温3000",), now(BED, state="on", percent=30, color_temp_kelvin=3000)),
    ("both", ("灯带暗一点，也暖一点",), now(STRIP, state="on", percent=50, color_temp_kelvin=3500)),
    ("scene", ("灯调成阅读模式",), now(ALL, effect="阅读模式")),
    ("scene", ("我要看电影，灯带开电影模式",), now(STRIP, effect="电视模式（影院模式）")),
    ("scene", ("床头灯开夜灯模式",), now(BED, effect="月光（夜间）模式")),
    ("scene", ("set the bedside lamp to reading mode",), now(BED, effect="阅读模式")),
    ("scene", ("餐厅的灯换成会客模式",), now(DINING, effect="会客模式")),
    ("cooler", ("冷气开睡眠模式",), now(COOLER, state="cool", preset_mode="sleep", temperature=25)),
    ("cooler", ("冷气开强力",), now(COOLER, state="cool", preset_mode="boost")),
    ("cooler", ("冷气调成省电模式",), now(COOLER, state="cool", preset_mode="eco")),
    ("cooler", ("冷气开强力", "强力关掉"), now(COOLER, state="cool", preset_mode="none")),
    ("cooler", ("冷气调到除湿",), now(COOLER, state="dry", preset_mode="none")),
    ("cooler", ("turn on powerful mode for the aircon",), now(COOLER, state="cool", preset_mode="boost")),
    ("look", ("床头灯现在多亮",), looked("home", "60")),
    ("look", ("灯带的色温是多少",), looked("home", "4000")),
    ("look", ("床头灯有什么模式可以选",), looked("home", "阅读", "日光")),
    ("look", ("我房间冷气有什么功能可以开",), looked("home", "睡眠|sleep", "省电|eco|节能")),
    ("later", ("晚上十一点把灯带换成暖光", "对"), later("12-22 23:00", STRIP, color_temp_kelvin=(2700, 3300))),
    ("later", ("每天晚上十点床头灯开月光模式", "对"), later("12-22 22:00", BED, effect="月光（夜间）模式")),
    ("later", ("晚上十点半床头灯调到百分之二十", "对"), later("12-22 22:30", BED, brightness_pct=20)),
    ("later", ("at 7 tomorrow morning set the ceiling light in my room to cool white", "yes"), later("12-23 07:00", CEILING, color_temp_kelvin=(5000, 6500))),
    ("later", ("半夜十二点床头灯调到最暗", "对"), later("12-23 00:00", BED, brightness_pct=(1, 5))),
    ("later", ("晚上十一点冷气开睡眠模式", "对"), later("12-22 23:00", COOLER, preset_mode="sleep")),
]


if __name__ == "__main__":
    run(CASES, HOUSE, _own_room)
