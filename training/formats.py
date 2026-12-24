"""The questions the model is asked, word for word the same in training, in the exam and in the live butler.

Devices: Xiaomi MiCU gives the model the home's devices with short ids and takes back which id does what
(https://arxiv.org/html/2606.01099, data https://github.com/xiaomi-research/iot_spec_llm). Devices that do the same
share one entry here, because 关厨房的灯 can mean 27 lamps.
"""

from __future__ import annotations

import json
from typing import Any

DO = ("on", "off", "set", "up", "down", "look", "ask")
WHAT = ("temperature", "mode", "wind", "swing", "brightness", "color_temp", "position")


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def device_system(rooms: list[dict[str, Any]], own: str | None, limits: dict[str, str]) -> str:
    """rooms: [{"name", "who", "devices": [{"id", "name", "kind"}]}]; limits: what each kind can be set to."""
    lines = []
    for room in rooms:
        kinds: dict[str, list[str]] = {}
        for device in room["devices"]:
            kinds.setdefault(device["kind"], []).append(f"{device['id']} {device['name']}")
        who = "（说话的人的房间）" if room["name"] == own else f"（{room['who']}的房间）" if room.get("who") else ""
        lines.append(f"{room['name']}{who} " + "；".join(f"{kind}：{'，'.join(names)}" for kind, names in kinds.items()))
    shown = {d["kind"] for room in rooms for d in room["devices"]}
    can = "\n".join(f"{kind}：{text}" for kind, text in limits.items() if kind in shown)
    return (
        "你是智能家居设备语音助手，听懂对方要哪些设备做什么，写成 JSON。\n"
        "没说哪里，就是说话的人自己房间里的；自己房间没有，才看其他地方。\n"
        "do：on 打开，off 关掉，set 调到，up 调高，down 调低，look 查看，ask 好几处都有、分不清是哪处。家里没有那样设备就写 []。\n"
        f"能调的：\n{can}\n设备：\n" + "\n".join(lines)
    )


def device_schema(ids: list[str]) -> dict[str, Any]:
    return {
        "type": "array",
        "maxItems": 8,
        "items": {
            "type": "object",
            "properties": {
                "do": {"enum": list(DO)},
                "ids": {"type": "array", "items": {"enum": ids}, "minItems": 1, "maxItems": 60},
                "what": {"enum": list(WHAT)},
                "value": {"type": ["number", "string"]},
            },
            "required": ["do", "ids"],
            "additionalProperties": False,
        },
    }


TIME_SYSTEM = """听懂对方说的时间，中文、英文、马来文都一样，写成 JSON。只写对方说到的，没说到的不写。
move 把原来的时间推后多久，提前加减号；after 从现在起多久以后；lasts 从开始到结束多久；before 要比那个时间早多久提醒。都写成 小时:分钟，如 1:30
days 几天后：今天 0，明天 1，后天 2，大后天 3，一个星期后 7；months 几个月后
week 这个星期 this，下个星期 next；weekday 星期几，1 到 7
month 几月；date 几号；last_date 到几号
whole 问的是整个星期 week、周末 weekend、整个月 month
start 几点，end 到几点：24小时制，下午3点是 15:00，晚上12点是 24:00。没说早上还是晚上，就选平常人会做这件事的时间
repeat 每天 daily，每星期 weekly，每月 monthly，每年 yearly"""
TIME_KEYS = ("move", "after", "days", "months", "week", "weekday", "month", "date", "last_date", "whole", "start", "end", "lasts", "before", "repeat")


def intent_system(tags: dict[str, str], chat: str) -> tuple[str, dict[str, str]]:
    """tags: intent name -> description. The same text as LocalModel.intent."""
    letters = {chr(65 + i): name for i, name in enumerate(tags)}
    described = {**{letter: tags[name] for letter, name in letters.items()}, chr(65 + len(letters)): chat}
    text = (
        "You are Qwen, created by Alibaba Cloud. You are a helpful assistant.\n"
        f"You should choose one tag from the tag list:\n{json.dumps(described, ensure_ascii=False)}\nJust reply with the chosen tag."
    )
    return text, {**{name: letter for letter, name in letters.items()}, "chat": chr(65 + len(letters))}
