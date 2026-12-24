"""Home devices tool for the AgentScope core, following Home Assistant Assist's target slots."""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Callable
from typing import Any

from butler.heard import likeness, sounds

_ACTIONS = frozenset({"on", "off", "set", "up", "down", "look"})
_DOMAIN_TO_KIND = {"light": "灯", "climate": "冷气", "fan": "风扇", "cover": "窗帘", "switch": "开关"}
_KIND_WORDS = {"灯": "light", "灯光": "light", "冷气": "climate", "空调": "climate", "风扇": "fan", "电扇": "fan", "窗帘": "cover", "开关": "switch"}
_HVAC_MODE = {"制冷": "cool", "制热": "heat", "除湿": "dry", "送风": "fan_only", "自动": "auto"}
# Home Assistant's standard presets, each unit names the ones it has. https://developers.home-assistant.io/docs/core/entity/climate/
_PRESET = {"强力": "boost", "省电": "eco", "睡眠": "sleep", "舒适": "comfort", "外出": "away", "在家": "home", "活动": "activity"}
# "A bit" without a number, as Home Assistant does it itself: 10 % brightness (components/light/device_action.py)
# and 500 K (components/alexa/handlers.py, async_api_decrease_color_temp).
_A_BIT = {"brightness": 10, "color_temp": 500}
_NO_SCENE = "空场景"  # what Xiaomi lamps report when they are in none of their scenes
_FAN_MODE = {"自动": "auto", "静音": "quiet", "低": "low", "中": "medium", "高": "high"}
_FAN_ORDER = ("quiet", "silent", "low", "medium", "mid", "high", "strong", "turbo")
_STATE_LABELS = {"on": "开着", "off": "关着", "open": "开着", "closed": "关着", "offline": "离线", "cool": "制冷", "heat": "制热", "dry": "除湿", "fan_only": "送风", "auto": "自动", "heat_cool": "自动"}
_FAN_LABELS = {"auto": "风速自动", "quiet": "风速静音", "silent": "风速静音", "low": "风速低", "medium": "风速中", "mid": "风速中", "high": "风速高", "strong": "风速强", "turbo": "风速强劲"}
_SWING_OFF = frozenset({"关", "关掉", "固定", "停", "不动", "不要动", "别动", "不摆"})
_SWING_ON = frozenset({"开", "打开", "摆", "摆动", "动", "自动", "上下", "上下摆动"})
_WHOLE_HOME = frozenset({"全家", "全屋", "全部", "所有", "所有房间"})
_NOT_SAID = "没说"
_EVERYWHERE = "整个家"
_NOT_HERE = "这里没有"
_DOING = {"on": "打开", "off": "关掉", "set": "调整", "up": "调高", "down": "调低"}
_EVERY_KIND = {"light": "全部灯", "climate": "全部冷气", "fan": "全部风扇", "cover": "全部窗帘", "switch": "全部开关"}
_OWN_ROOM = re.compile(r"(?:我|对方)(自己)?(这|那)?(里|边)?(房间|房|屋)?")
_JUST_A_ROOM = re.compile(r"(这|那)?(里|边|个|间)?(房间|房|屋|卧室|睡房)(里|里面)?")
_SPLIT_ROOMS = re.compile(r"[、,，和跟\s]+")


def _most_speeds(devices: list[dict[str, Any]]) -> list[str]:
    return max((d.get("fan_modes") or [] for d in devices if d.get("kind") == "climate"), key=lambda m: len(_speeds(m)), default=[])


def _ends(devices: list[dict[str, Any]]) -> dict[str, tuple[float, float]]:
    """The lowest and the highest number of every setting in this home."""
    ends = {"brightness": (0, 100), "position": (0, 100), "fan_speed": (1, len(_speeds(_most_speeds(devices))) or 100)}
    limits = [(d["min_temp"], d["max_temp"]) for d in devices if d.get("kind") == "climate" and all(isinstance(d.get(k), (int, float)) for k in ("min_temp", "max_temp"))]
    return ends | ({"temperature": (min(lo for lo, _ in limits), max(hi for _, hi in limits))} if limits else {})


def _rooms_said(devices: list[dict[str, Any]], said: str) -> list[str]:
    """The rooms whose name stands in the sentence, as said there; not 走道 out of the lamp 走道射灯3."""
    of = lambda *keys: {n for d in devices for k in keys for n in ([d.get(k)] if isinstance(d.get(k), str) else d.get(k) or ()) if n and n in said}
    rooms, found, rest = of("room", "room_aliases"), [], said
    for name in sorted(rooms | of("name", "aliases"), key=len, reverse=True):
        if name in rest:
            rest = rest.replace(name, " ")
            found += [name] if name in rooms else []
    return found


def home_tool(backend: Any) -> dict[str, Any]:
    """Build the HOME tool schema dynamically with free-copied rooms and reachable kind enum."""
    devices, _, _ = _load_devices(backend)
    settings = [s for s in ("temperature", "brightness", "color_temp", "fan_speed", "position") if any(_supports_setting(d, s) for d in devices)]
    # What the numbers mean is told here, so that the model turns 最大 into a number itself.
    modes, ends = _most_speeds(devices), _ends(devices)
    winds = _speed_numbers(modes) + (f"；一共 {len(_speeds(modes))} 档，{len(_speeds(modes))} 最大，1 最小" if _speeds(modes) else "")
    degrees = f"（冷气最低 {_clean_num(ends['temperature'][0])} 度，最高 {_clean_num(ends['temperature'][1])} 度）" if "temperature" in ends else ""
    examples = backend.person_registry.whose_examples(backend.caller) if backend.person_registry is not None else "我"
    # The home's own names, found first and shown with the form: 家庭间 was read as 全家, or as no place at all.
    there = "、".join(f"「{room}」" for room in _rooms_said(devices, str(backend.current_goal or "")))
    is_room = f"。这句话里的{there}是家里一个房间的名字" if there else ""
    own_room = _match_room(backend, devices, str(backend.default_room() or ""))
    own = "、".join(dict.fromkeys(str(d["name"]) for d in own_room))
    # Places given here as examples were filled in as the answer: 二楼 for 底楼, 厨房 for a fan without a room.
    # A field of its own: offered among the modes, the model wrote 制冷 for it.
    mould = {"part": {"type": "string", "enum": ["机器本身", "防霉"], "description": "对方要开或关的是冷气机器本身，还是它的防霉功能（关机后继续吹风吹干机器）"}} if any(d.get("mold_proof") for d in devices) else {}
    return {
        "name": "home",
        # Home Assistant tells its own assistants what devices there are ("Static Context"). Without the names 关灯带和床上面的灯
        # was read as 关灯, 带和… and the whole room went dark. With every room listed the model did worse than with one.
        # https://github.com/home-assistant/core/blob/2025.6.0/homeassistant/helpers/llm.py
        "context": (f"对方自己房间里的设备：{own}。" if own else "") + say_nicknames(devices),
        "description": "控制家里设备（立刻执行，不能定时）。on 打开（窗帘拉开；冷气/灯可同时带 number 或 mode，没说就照原来的设定开），off 关闭（窗帘关上/拉上），set 设具体数值或模式，up 调高/调亮/调大/再拉开，down 调低/调暗/调小/再合上（说了幅度填 number，没说不填）。两个设备要做的事不同，就分两次调用。",
        "input_schema": {
            "type": "object",
            "properties": {
                # Without a place to put it, 灯都关掉，除了灯带 came back as 灯.
                "keep": {"type": "string", "description": "先看对方有没有说哪几样设备要留着、不要动，有就写名字，几样用、隔开；没说不填"},
                "room": {"type": "string", "description": f"哪个房间、楼层或谁的（提到了就写上，中文照抄，英文或马来文翻成中文，几处用、隔开，如 {examples}、全家）；这句话没提任何地方或人，才写 没说{is_room}"},
                "device": {"type": "string", "description": "什么设备：对方说的是其中几样，就写那几样的名字；说整类就写 灯、冷气、风扇、全部；几样用、隔开"},
                **mould,
                "action": {"type": "string", "enum": ["on", "off", "set", "up", "down"], "description": "on 打开；off 关掉；set 调到某个数值或模式；up 调高、调亮；down 调低、调暗"},
                "setting": {"type": "string", "description": "number 或调高调低说的是哪一项", **({"enum": settings} if settings else {})},
                "number": {"type": ["number", "string"], "description": f"目标数值或变化幅度{degrees}；没说不填"},
                "mode": {"type": "string", "description": "冷气的模式，照抄，如 制冷、除湿；没说不填"},
                "wind": {"type": ["integer", "string"], "description": f"冷气的风速，填号码：{winds}；没说不填"},
                "swing": {"type": "string", "description": "冷气的扇叶（摆风）要摆动还是固定；没说不填"},
            },
            "required": ["room", "device", "action"],
        },
    }


def say_nicknames(devices: list[dict[str, Any]]) -> str:
    called = "、".join(f"{n}就是{d['name']}" for d in devices for n in d.get("nicknames") or ())
    return f"对方自己的叫法：{called}。" if called else ""


def spaced(backend: Any, text: str) -> str:
    """The names of the home's own devices and rooms, and what sounds like one, set apart by a space in front.

    The tokenizer cuts 关灯带 into 关灯|带, so that the model never sees 灯带. https://arxiv.org/abs/2405.17067
    """
    devices, _, _ = _load_devices(backend)
    names = {str(n) for d in devices for n in (d.get("name"), d.get("room"), *(d.get("aliases") or ()), *(d.get("room_aliases") or ())) if n}
    names |= {str(d["name"]).removeprefix(str(d["room"])) for d in devices if d.get("room")}  # 大厅灯带 is called 灯带 as well
    heard = [(sounds(c) or [None])[0] for c in text]
    taken = [False] * len(text)
    edges: set[int] = set()
    for name in sorted(names, key=lambda n: (-len(n), n)):
        full, size = sounds(name), len(name)
        if size < 2 or len(full) != size:  # one sound a character, so that both line up
            continue
        for at in range(len(text) - size + 1):
            here = heard[at : at + size]
            if not any(taken[at : at + size]) and all(h and (h[0] == f[0] or h[1] == f[1]) for h, f in zip(here, full)):
                taken[at : at + size] = [True] * size
                edges.add(at)  # not behind it: 前铺 的灯全部关掉 was no longer read as every lamp
    return re.sub(" +", " ", "".join((" " if i and i in edges else "") + c for i, c in enumerate(text)))


def _ask(fill: Any, system: str, said: str, properties: dict[str, Any]) -> dict[str, Any]:
    form = {"type": "object", "properties": properties, "required": list(properties)}
    return fill([{"role": "system", "content": system}, {"role": "user", "content": said}], form)


def _as_said(words: Any, said: str) -> str:
    """Copied words without the spaces that `spaced` put in for the model; 店面 的灯 was taken for a name."""
    letters = "".join(str(words or "").split())
    there = re.search(r"\s*".join(map(re.escape, letters)), said) if letters else None
    return there.group(0) if there else str(words or "").strip()


def copy_out(backend: Any, fill: Any, said: str) -> dict[str, Any]:
    """The words for the things and the place in this sentence, copied as they are; the form shortens them."""
    system = (
        "家里的人对管家说了一句控制设备的话。把话里的词照原样摘出来，不翻译、不改字，设备的叫法要摘完整。\n"
        "things：要操作的设备，一样一项。\nleave：说了要留着、不要动的设备；没有就空着。\nplace：设备在哪个房间、楼层或谁的房间；没说就填 没说。"
    )
    copied = {"type": "array", "items": {"type": "string"}, "maxItems": 4}
    read = _ask(fill, system, spaced(backend, said), {"things": copied, "leave": {**copied, "maxItems": 3}, "place": {"type": "string"}})
    # What the sentence has not is no copy: 卧室 came from 我要睡了, 床上的灯 from 床上面的灯.
    copy = lambda words: _as_said(words, said) if _plain(words) in _plain(said) else ""
    read = {slot: [w for w in map(copy, words or []) if w] if isinstance(words, list) else copy(words) for slot, words in read.items()}
    where = read["place"] = read.get("place") or ""
    devices, _, closed = _load_devices(backend)
    if read["place"] and not _match_room(backend, [*devices, *closed], where):
        # Said in another language or in other words: which room of this home it is, chosen from the real ones.
        rooms = list(dict.fromkeys(str(d["seen_room"]) for d in devices if d.get("room")))
        # 家里 was among none of them, and 家里的灯 went dark only in the own room.
        rooms.append(_EVERYWHERE)
        system = f"下面的话指的是哪个地方？都不是就选 {_NOT_SAID}。地方：{'、'.join(rooms)}"
        chosen = _ask(fill, system, where, {"room": {"type": "string", "enum": [*rooms, _NOT_SAID]}}).get("room")
        read["place"] = "全家" if chosen == _EVERYWHERE else chosen if chosen in rooms else ""
    return read


def as_ordered(backend: Any, fill: Any, said: str, args: dict[str, Any]) -> dict[str, Any]:
    """The number that was said, where the form has another one.

    Shown that a cooler goes from 16 to 30, it wrote 16 for 45 degrees and 3 for level 9, and nobody heard of it. For
    开到最大 it is meant to work the number out, and there no number stands in the sentence.
    """
    if args.get("action") not in ("on", "set"):
        return args
    ends = _ends(_load_devices(backend)[0])
    for slot in ("number", "wind"):
        setting = "fan_speed" if slot == "wind" else str(args.get("setting") or "temperature")
        filled = _as_number(args.get(slot))
        if filled is None or filled not in ends.get(setting, ()) or str(_clean_num(filled)) in re.findall(r"\d+(?:\.\d+)?", said):
            continue
        what = "风速要几档" if setting == "fan_speed" else "要调到多少"
        system = f"对方对管家说了一句控制设备的话。words：{what}，把原话里讲数值的那几个字照抄；number：这几个字是多少，合不合理都照写。"
        read = _ask(fill, system, said, {"words": {"type": "string"}, "number": {"type": "number"}})
        words = "".join(str(read.get("words") or "").split())
        if words and words in "".join(said.split()) and any(unicodedata.numeric(c, None) is not None for c in words):
            args = {**args, slot: _as_number(read.get("number"))}
    return args


def whole_or_own(fill: Any, said: str, args: dict[str, Any]) -> dict[str, Any]:
    """Whether every lamp this person may use is meant, where the form has no place.

    家里的灯全部关掉 went dark only in the own room. Told in the form itself, it spoiled the device beside it: 关灯 took the
    fan as well. Asked on its own, 关掉全部的灯 counts as the whole home too, so the place must stand in the sentence;
    where it does not, it stays with the own room.
    """
    if str(args.get("room") or _NOT_SAID).strip() != _NOT_SAID or not is_kind(str(args.get("device") or "")):
        return args
    system = "对方对管家说了一句关于设备的话。whole：他说的范围是不是整个家、每一间都算。没说范围就是 false。"
    if not _ask(fill, system, said, {"whole": {"type": "boolean"}}).get("whole"):
        return args
    system = "家里的人对管家说了一句控制设备的话。where：这些设备在哪里，把原话里讲地方的字照抄（房间、楼层、谁的、家里、全屋）；没说就填 没说。"
    where = _plain(str(_ask(fill, system, said, {"where": {"type": "string"}}).get("where") or ""))
    # From English and Malay it comes back translated, and there all lights without a place came back as none.
    copied = where in _plain(said) or not re.search(r"[\u4e00-\u9fff]", said)
    return {**args, "room": "全家"} if where not in ("", _NOT_SAID) and copied else args


def _choose(fill: Any, question: str, said: str, options: list[str]) -> int | None:
    """Which of the options, by its letter; the options stand in the question, the form alone does not show them to the model."""
    letters = [chr(65 + i) for i in range(len(options))]
    system = f"{question}只回一个字母。\n" + "\n".join(f"{letter} {option}" for letter, option in zip(letters, options))
    want = _ask(fill, system, said, {"want": {"type": "string", "enum": letters}}).get("want")
    return letters.index(want) if want in letters else None


def device_order(backend: Any, fill: Any, said: str, args: dict[str, Any], later: bool = False) -> dict[str, Any]:
    """What the devices shall be set to, chosen from what they can do, once it is known which they are.

    The form of the whole home knows neither which white is warm nor the scenes of a lamp: 亮一点 and 暖光 came without a
    number and were asked back, 阅读模式 was lost. One letter first, then the value of that one thing: with a field for
    everything at once the model left them all empty. For `later` nothing is brighter or warmer than now.
    """
    action = str(args.get("action") or "")
    setting, number, words = _read_order(args)
    in_words = number is not None and str(_clean_num(number)) in re.findall(r"\d+(?:\.\d+)?", said)
    if action in ("on", "off", "set") and not in_words and args.get("part") != "防霉":  # 冷气开强力 came with 16 degrees nobody said
        # Asked once it is a cooler: with 强力, 省电 and 睡眠 in the form of the whole home, tutup lampu left six of seven lamps on.
        matched, early = _find_devices(backend, args, action, setting)
        presets = [word for word, value in _PRESET.items() if any(value in (d.get("preset_modes") or []) for d in matched)]
        if early is None and presets and all(d.get("kind") == "climate" for d in matched):
            options = ["冷气机器本身：开、关、温度、风速、制冷、除湿", *(f"{word}功能，要用或不要了" for word in presets)]
            if part := _choose(fill, "对方说到家里的冷气。他要动的是哪一样？", said, options):
                part = presets[part - 1]
                chosen = _choose(fill, f"对方说到冷气的{part}功能。他要的是哪一种？", said, [f"用{part}、开{part}", f"关掉{part}、不要{part}", "只是在问"])
                kept = {k: v for k, v in args.items() if k not in ("setting", "number", "mode", "wind", "swing")}
                return {**kept, "part": part, "action": ("on", "off", "set" if later else "look")[chosen or 0]}
            return args
    if action not in ("on", "set", "up", "down") or (action == "on" and number is None and not words and not setting):
        return args
    if number is not None and setting in _A_BIT and (action in ("up", "down") or in_words):
        return args
    matched, early = _find_devices(backend, args, action, setting)
    if early is not None or any(d.get("kind") != "light" for d in matched):
        return args
    can = max(((d.get("supported_services") or {}).get("light.turn_on") or {} for d in matched), key=len, default={})
    scenes = [e for e in dict.fromkeys(e for d in matched for e in d.get("effects") or ()) if not e.startswith(_NO_SCENE)]
    low, high = next((d["kelvin_range"] for d in matched if d.get("kelvin_range")), (2700, 6500))
    menu: dict[tuple[str, str], str] = {}
    if "brightness_pct" in can and setting != "color_temp":
        menu |= {("up", "brightness"): "比现在亮一点", ("down", "brightness"): "比现在暗一点", ("set", "brightness"): "指定的亮度：百分之几、几成、一半、最亮、最暗"}
    if "color_temp_kelvin" in can and setting != "brightness":
        menu |= {("down", "color_temp"): "比现在再暖一点", ("up", "color_temp"): "比现在再白一点", ("set", "color_temp"): "换成某种光：白光、黄光、暖光、自然光、最暖、最冷、几千K"}
    if scenes:
        menu[("set", "scene")] = f"灯自带的模式：{'、'.join(scenes)}"
    menu = {k: v for k, v in menu.items() if k[0] == "set" or not later}
    if not menu:
        return args
    menu[("look", "")] = "没有说调成什么" if later else "没有要调，只是在问"  # 有什么模式可以选 made the lamp darker
    if (chosen := _choose(fill, "对方说到家里的灯。他要的是哪一种？", said, list(menu.values()))) is None:
        return args
    how, what = list(menu)[chosen]
    if later and how == "look":
        return args
    args = {**{k: v for k, v in args.items() if k not in ("number", "mode", "wind", "swing")}, "action": how, "setting": what}
    if how == "look":
        return args
    if how != "set":
        return {**args, "number": number if number is not None and action == how else _A_BIT[what]}
    if what == "scene":
        scene = _choose(fill, "对方说到灯的模式。他要的是哪一个？", said, [*scenes, "没有说是哪一个，或者只是问有哪些"])
        return {**args, "mode": scenes[scene]} if scene is not None and scene < len(scenes) else {**args, "action": "set" if later else "look"}
    asked = {
        "brightness": ("对方要调灯的亮度。number：调到百分之几，1 是最暗，50 是一半，100 是最亮。", 1, 100),
        "color_temp": (f"对方要换灯光的颜色。number：换成多少 K。{low} 是暖光（黄），4000 是自然光，{high} 是冷白光。", low, high),
    }[what]
    return {**args, "number": _ask(fill, asked[0], said, {"number": {"type": "integer", "minimum": asked[1], "maximum": asked[2]}}).get("number")}


def _tick(fill: Any, pool: list[dict[str, Any]], phrases: list[str]) -> list[str]:
    """Which of the few devices of one place the copied words mean, offered by their real names."""
    names = list(dict.fromkeys(str(d["name"]) for d in pool))
    kinds = [_EVERY_KIND[k] for k in dict.fromkeys(d.get("kind") for d in pool) if k in _EVERY_KIND]
    rooms = "、".join(dict.fromkeys(str(d["seen_room"]) for d in pool))  # without it, garaj was ticked in part
    system = f"{rooms}的设备：{'、'.join(names)}。\n对方用自己的话叫了其中一些设备。which：指的是哪几个；只说了一类、没分哪一个，就选那一类的全部；说的东西这里没有就选 {_NOT_HERE}。"
    which = {"type": "array", "items": {"type": "string", "enum": [*names, *kinds, _NOT_HERE]}, "maxItems": 8}
    picked = _ask(fill, system, "、".join(phrases), {"which": which}).get("which") or []
    of_kind = {word: kind for kind, word in _EVERY_KIND.items()}
    if _NOT_HERE in picked:
        return []  # without this choice 鱼缸灯 was ticked as the light strip
    return [n for p in picked for n in ([str(d["name"]) for d in pool if d.get("kind") == of_kind[p]] if p in of_kind else [p])]


def _which(fill: Any, pool: list[dict[str, Any]], said: str, doing: str, beside: bool = False) -> tuple[list[str], str]:
    """Which devices of one place the whole sentence means, chosen on the list of that place; and the words used for them.

    The form is written before the model sees that list, so it lost 左边 and 第二盏. Measured on 57 sentences: from the
    whole sentence 55 right, from copied words 36 of 46. Asked first whether the list has it, it no longer picks something else.
    `beside`: the sentence is also about another place; without being told, it then found nothing here.
    """
    places: dict[str, list[str]] = {}
    for d in pool:
        room = str(d["seen_room"]).replace("您", "对方")
        also = [str(n) for n in dict.fromkeys((d.get("room"), *(d.get("room_aliases") or ()))) if n and n != room]
        places.setdefault(f"{room}（也叫{'、'.join(also)}）" if also else room, []).append(str(d["name"]))
    names = list(dict.fromkeys(str(d["name"]) for d in pool))
    of_kind = {_EVERY_KIND[k]: k for k in dict.fromkeys(d.get("kind") for d in pool) if k in _EVERY_KIND}
    only = f"现在只看{'、'.join(dict.fromkeys(str(d['room']) for d in pool))}，话里的别处不用管。" if beside else ""
    system = (
        f"家里的人对管家说了一句控制设备的话，管家从那个房间的设备名单里找出是哪几个。{only}\n"
        f"called：话里怎么叫要{doing}的设备，照抄。\nhere：名单里有没有这样东西。\n"
        f"which：要{doing}的是名单里的哪几个；只说了一类、没分哪一个，就选那一类的全部。"
    )
    listed = "；".join(f"{room}的设备名单：{'、'.join(dict.fromkeys(there))}" for room, there in places.items())
    read = _ask(
        fill, system, f"{listed}\n话：{said}",
        {
            "called": {"type": "string"}, "here": {"type": "string", "enum": ["名单里有", "名单里没有"]},
            "which": {"type": "array", "items": {"type": "string", "enum": [*names, *of_kind]}, "maxItems": len(names)},
        },
    )
    called = str(read.get("called") or "").strip()
    plain = "".join(called.split())
    if _plain(called) not in map(_plain, names):
        # The place is settled already: 家庭间的灯 is every lamp there, yet only the one called just 灯带 was picked.
        words = {_plain(n) for d in pool for n in (d.get("room"), d.get("seen_room"), *(d.get("room_aliases") or ())) if n}
        rest = next((_plain(called).removeprefix(w) for w in sorted(words, key=len, reverse=True) if _plain(called).startswith(w)), _plain(called))
        plain = rest if rest in _KIND_WORDS else plain
        sort = [n for n in names if rest and _plain(n).endswith(rest)]
        if rest not in map(_plain, names) and 1 < len(set(read.get("which") or [])) and set(read["which"]) <= set(sort):
            return sort, called  # 射灯 is all eight of them; six were picked. One alone was chosen: 窗口左边的射灯, copied as 射灯
    if read.get("here") == "名单里没有":
        return [n for n in names if n in plain], called
    if plain in _KIND_WORDS:
        return [str(d["name"]) for d in pool if d.get("kind") == _KIND_WORDS[plain]], called
    picked = [n for p in read.get("which") or [] for n in ([str(d["name"]) for d in pool if d.get("kind") == of_kind[p]] if p in of_kind else [p])]
    return list(dict.fromkeys(picked)), called


def _plain(text: Any) -> str:
    return "".join(str(text).lower().split()).replace("的", "")


def is_kind(device: str) -> bool:
    """Whether a form names no single thing, only a kind (灯) or everything."""
    return all(re.sub(r"^(全部|所有)(?=.)", "", w.strip()) in {*_KIND_WORDS, *_WHOLE_HOME} for w in re.split("[、，,]", device) if w.strip())


def dark_is_off(args: dict[str, Any]) -> dict[str, Any]:
    """Brightness 0 is off, as in Home Assistant: "If brightness is set to 0, this service will turn the light off."

    https://github.com/home-assistant/core/blob/2025.6.0/homeassistant/components/light/__init__.py
    """
    if args.get("action") == "set" and str(args.get("setting") or "") == "brightness" and _as_number(args.get("number")) == 0:
        return {**{k: v for k, v in args.items() if k not in ("setting", "number")}, "action": "off"}
    return args


def _is_said(backend: Any, devices: list[dict[str, Any]], room: str, said: str) -> bool:
    """Whether the sentence itself has this room, by any of its names."""
    people = backend.person_registry
    sentence = _plain(people.real_names(backend.caller, said)[0] if people is not None else said)
    one = lambda r: any(_plain(n) in sentence for n in (r, *(n for d in _match_room(backend, devices, r) for n in (d.get("room"), *(d.get("room_aliases") or ())) if n)))
    return all(one(r) for r in _SPLIT_ROOMS.split(room) if r)


def _named_in(devices: list[dict[str, Any]], said: str) -> list[dict[str, Any]]:
    """The devices whose whole name stands in the sentence; 灯带 inside 鞋柜下面灯带 is not one of them.

    Home Assistant finds its devices the same way, by the names it has: helpers/intent.py, async_match_targets.
    """
    sentence = _plain(said)
    there = {_plain(d["name"]) for d in devices if _plain(d["name"]) and _plain(d["name"]) in sentence}
    return [d for d in devices if _plain(d["name"]) in there and not any(_plain(d["name"]) in n and _plain(d["name"]) != n for n in there)]


def join(backend: Any, fill: Any, said: str, copied_words: Callable[[], dict[str, Any]], args: dict[str, Any], absent: str = "") -> dict[str, Any]:
    """The form, with what it lost taken from the copied words: the place, and which things of that place.

    `absent` is what an earlier order of the same message asked for and this home has not.
    """
    devices, _, closed = _load_devices(backend)
    if (meant := own_words(devices, args, said)) != args:
        return meant
    args, apart = dict(args), spaced(backend, said)
    said_room = str(args.get("room") or "").strip()
    said_room = "" if said_room == _NOT_SAID else said_room
    # A room that is closed to this person is still a room: it must be refused, not replaced.
    known = any(r in _WHOLE_HOME or _match_room(backend, [*devices, *closed], r) for r in _SPLIT_ROOMS.split(said_room) if r)
    names = {str(d["name"]) for d in devices}
    in_place = {str(d["name"]) for r in _SPLIT_ROOMS.split(said_room or str(backend.default_room() or "")) if r for d in _match_room(backend, devices, r)}
    slots = {slot: [w.strip() for w in re.split("[、，,]", str(args.get(slot) or "")) if w.strip() not in ("", _NOT_SAID)] for slot in ("device", "keep")}
    called_here = {n for r in _SPLIT_ROOMS.split(said_room or str(backend.default_room() or "")) if r for d in _match_room(backend, devices, r) for n in (d["name"], *(d.get("aliases") or ()))}
    real = [w for w in slots["device"] if is_kind(w) or _plain(w) in _plain(said) or any(w in str(n) for n in called_here)]
    if real and len(real) < len(slots["device"]):  # written out from 别的灯都关, with a lamp that neither the sentence nor the room has
        slots["device"], args["device"] = real, "、".join(real)
    single = [w for w in slots["device"] if not is_kind(w)]
    if single and len(single) < len(slots["device"]) and not slots["keep"]:
        # 关掉所有的灯，除了灯带 came as 灯、灯带 in one slot; the copied words know which of them stays.
        stay = [w for w in single if any(likeness(str(p), w) for p in copied_words().get("leave") or [])]
        slots = {"device": [w for w in slots["device"] if w not in stay], "keep": stay}
        args.update({slot: "、".join(words) for slot, words in slots.items() if words})
    here = _match_room(backend, devices, str(backend.default_room() or ""))
    everywhere = bool(_WHOLE_HOME.intersection(_SPLIT_ROOMS.split(said_room)))
    own = known and not everywhere and _match_room(backend, devices, said_room) == here
    heard_room = not said_room or everywhere or _is_said(backend, [*devices, *closed], said_room, said)
    # The own room comes first: 关灯带 is the lamp there, called 房间灯带, not the one of the brother that is called just 灯带.
    named = [d for d in _named_in(devices, said) if any(w in str(d["name"]) for w in slots["device"]) and not any(str(d["name"]) in n for n in in_place)]
    alone = len({d["name"] for d in named}) == len(named)
    if named and alone and not slots["keep"] and (not said_room or not heard_room or all(said_room in str(d["name"]) for d in named)):
        return {**args, "room": _NOT_SAID, "device": "、".join(str(d["name"]) for d in named)}  # 走道射灯3 is no lamp of the 走道
    was_said = all(_plain(w) in _plain(said) for w in slots["device"])
    if known and not heard_room and not (own and was_said) and _match_room(backend, devices, said_room):
        # Translated before the real rooms were seen: bilik teh became 小芳. Chosen once more, among the real ones.
        place = copied_words().get("place")
        if place and {d["entity_id"] for d in _match_room(backend, devices, place)} != {d["entity_id"] for d in _match_room(backend, devices, said_room)}:
            args["room"] = said_room = place
            in_place = {str(d["name"]) for d in _match_room(backend, devices, place)}
    if known and all(w in in_place and _plain(w) in _plain(said) for words in slots.values() for w in words):
        return args  # all of them were said, and are real names of that very place; for 开灯带 the form wrote the only lamp there is
    if not known and (place := copied_words().get("place")) and (said_room or place != "全家"):  # 我到家了，开灯 has a home in it as well
        args["room"] = place
    elif said_room and not known:
        # The form wrote a device, or what stands beside it, where the place goes: 收银台左边那盏.
        beside_it = [said_room] if any(said_room in str(d["name"]) for d in devices) else [w for w in slots["device"] if w not in _KIND_WORDS and w not in _WHOLE_HOME]
        named = [d for d in devices if any(w in str(d["name"]) for w in beside_it)]
        if named:
            picked = _which(fill, named, apart, _DOING.get(str(args.get("action") or ""), "查看"))[0] if len(named) > 1 else []
            return {**args, "room": _NOT_SAID, "device": "、".join(picked or beside_it)}
    elif not said_room and slots["device"] and all(w in in_place and _plain(w) in _plain(said) for words in slots.values() for w in words):
        return args  # the same for the own room
    places = sorted({str(n) for d in devices for n in (d.get("room"), d.get("seen_room"), *(d.get("room_aliases") or ())) if n}, key=len, reverse=True)
    room = str(args.get("room") or "").strip()
    room = "" if room == _NOT_SAID else room
    if _WHOLE_HOME.intersection(_SPLIT_ROOMS.split(room)):
        return args
    wanted = [r for r in _SPLIT_ROOMS.split(room) if r] or [str(backend.default_room() or "")]
    pool = list({d["entity_id"]: d for r in wanted for d in _match_room(backend, devices, r)}.values())
    if not pool:
        return args
    if slots["device"] and not slots["keep"] and not _WHOLE_HOME.intersection(slots["device"]):
        kinds = {_KIND_WORDS[w] for w in slots["device"] if w in _KIND_WORDS}
        if len(kinds) == len(slots["device"]):
            pool = [d for d in pool if d.get("kind") in kinds]
            if len({d["name"] for d in pool}) <= len(kinds):
                return args  # one of each kind: nothing to choose
        reached = {d["room"] for d in pool}
        beside = any(_is_said(backend, devices, str(room), said) for room in {d["room"] for d in devices if d.get("room")} - reached)
        picked, called = _which(fill, pool, apart, _DOING.get(str(args.get("action") or ""), "查看"), beside)
        called = _as_said(called, said)
        if len(slots["device"]) > 1 and all(w in in_place for w in slots["device"]) and not set(picked) & set(slots["device"]):
            return args  # 留床头灯就好，别的灯都关: the form had written out the others, the second look found the one to keep
        meant = [[n for n in dict.fromkeys(str(d["name"]) for d in pool) if w in n] for w in slots["device"]]
        if all(len(m) == 1 for m in meant) and (was_said or {m[0] for m in meant} <= set(picked)):
            # What was said and is one thing here stays: 大厅只开灯带 got the ceiling lamp. And 除了灯带，其他灯都关 came as
            # one order a lamp, where the whole sentence gave every lamp to each of them.
            sure = [m[0] for m in meant]
            picked = [*sure, *(n for n in picked if n not in sure and _plain(n) in _plain(said))]
        if kinds and len(pool) / 2 < len(picked) < len({d["name"] for d in pool}):
            rest = [_plain(t) for t in copied_words().get("things") or []]
            for place in places:
                rest = [t.replace(_plain(place), "") for t in rest]
            if rest and all(t in _KIND_WORDS for t in rest):
                return args  # only the kind was said; writing out seven names, one was forgotten
        if any(_plain(called) == _plain(n) for d in pool for n in (d.get("room"), d.get("seen_room"), *(d.get("room_aliases") or ())) if n):
            return args  # only a place was said, 大厅的: which thing it is comes from before, and the form has it
        if not picked:
            things = [t for t in (str(t).replace("的", "") for t in copied_words().get("things") or []) if t and t not in _KIND_WORDS]
            alike = lambda where: [d for d in where if any(likeness(t, str(n)) for t in things for n in (d["name"], *(d.get("aliases") or ())))]
            picked = [str(d["name"]) for d in alike(pool)]  # 门扣灯 is how 门口灯 was heard
            if not picked and not copied_words().get("place") and (elsewhere := alike(devices)):
                if len({d["seen_room"] for d in elsewhere}) > 1:
                    return {**args, "one_of": [_label(d) for d in elsewhere]}
                args["room"], picked = _NOT_SAID, [str(d["name"]) for d in elsewhere]
        if kinds and set(picked) == {d["name"] for d in pool}:
            return args  # every one of that kind, as the form has it
        if not picked and called and called not in _KIND_WORDS and (kinds or was_said or absent):
            # The lamp of the fish tank, which there is not, must not become every lamp, nor another one on a second try.
            return {**args, "absent": absent or (called if kinds else "、".join(slots["device"])), "has": list(dict.fromkeys(str(d["name"]) for d in pool))}
        return {**args, "device": "、".join(dict.fromkeys(picked))} if picked else args
    read = copied_words()
    for slot, copied in (("device", "things"), ("keep", "leave")):
        words = slots[slot]
        if not words or all(w in names for w in words):
            continue
        if not room and not all(w in _KIND_WORDS or w in _WHOLE_HOME or any(likeness(w, n) for n in names) for w in words):
            continue  # 鱼缸灯 is nothing the home has: not one to choose from the own room, the search says so
        phrases = [str(p).strip() for p in read.get(copied) or [] if str(p).strip()] or (words if slot == "keep" else [])
        if slot == "device":  # asked for 只留门口灯, the copy listed the kept lamp among the things
            phrases = [p for p in phrases if not any(_plain(p) in _plain(k) or _plain(k) in _plain(p) for k in slots["keep"])]
        picked: list[str] = []
        unclear = []
        # Beside something left alone, other words mean the rest (电器), which is no choice among a few.
        for phrase in [p for p in phrases if any(w in p for w in words)] or ([] if read.get("leave") and slot == "device" else phrases):
            what = phrase.replace("的", "")
            for place in places:
                what = what.replace(place.replace("的", ""), "")
            if not what or what in _KIND_WORDS or what in _WHOLE_HOME:
                continue  # only the place and the kind: there is nothing to choose between
            named = [str(d["name"]) for d in pool if likeness(what, str(d["name"]))]
            if not named and not room:  # not in the own room and no place said: the one that has that name
                named = [str(d["name"]) for d in devices if likeness(what, str(d["name"]))]
            picked += named
            unclear += [] if named else [phrase]
        if unclear:
            picked += _tick(fill, pool, unclear)
        if picked:
            args[slot] = "、".join(dict.fromkeys(picked))
    return args


def _missing(what: str, candidates: list[str] | None = None) -> dict[str, Any]:
    return {"ok": False, "missing": f"还没有改动，需要问清楚：{what}", **({"candidates": candidates} if candidates is not None else {})}


def _clean_num(val: float) -> int | float:
    return int(val) if float(val).is_integer() else round(float(val), 2)

def _as_number(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        return float(raw if isinstance(raw, (int, float)) else re.sub(r"[度%％Kk]$", "", str(raw).strip()))
    except ValueError:
        return None

_KIND_MEASURE = {"light": "盏灯", "climate": "台冷气", "fan": "台风扇", "cover": "扇窗帘", "switch": "个开关"}


def _room_prefix(room: str) -> str:
    return f"{room[:-3]}房间" if room.endswith("的房间") else room


def _label(d: dict[str, Any]) -> str:
    raw_room = str(d.get("room") or "").strip()
    room = str(d.get("seen_room") or raw_room).strip()
    name = str(d.get("name") or "").strip()
    if room and room != raw_room:
        short = name.removeprefix("房间")
        if raw_room and len(short) > len(raw_room) and short.startswith(raw_room):
            short = short[len(raw_room):]
        short = short.lstrip("的") or name
        return f"{_room_prefix(room)}的{short}"
    return name if (not room or room in name) else f"{room}{name}"


def _white(kelvin: Any) -> str:
    """How such light is called, by the groups of EN 12464-1: below 3300 K warm, up to 5300 K neutral, above that cool."""
    return f"色温{int(kelvin)}K，{'暖光' if kelvin < 3300 else '自然光' if kelvin <= 5300 else '冷白光'}"


def _describe_state(d: dict[str, Any]) -> str:
    raw = str(d.get("state") or "").strip().lower()
    if raw == "offline":
        return "离线"
    parts, kind = [_STATE_LABELS.get(raw, raw or "未知")], d.get("kind")
    if kind == "light":
        parts += ([f"亮度{d['brightness_pct']}%"] if d.get("brightness_pct") is not None else []) + ([_white(d["color_temp_kelvin"])] if d.get("color_temp_kelvin") is not None else [])
        parts += [f"模式：{d['effect']}"] if d.get("effect") and not str(d["effect"]).startswith(_NO_SCENE) else []
    elif kind == "climate":
        parts += ([f"设定{_clean_num(float(d['temperature']))}度"] if d.get("temperature") is not None else []) + ([f"当前{_clean_num(float(d['current_temperature']))}度"] if d.get("current_temperature") is not None else [])
        if raw != "off":  # what the fan would do says nothing about an air conditioner that is off
            parts += ([_wind_label(d["fan_mode"], d.get("fan_modes"))] if d.get("fan_mode") else []) + (["摆风关" if str(d["swing_mode"]).lower() == "off" else "摆风开"] if d.get("swing_mode") else [])
            preset = str(d.get("preset_mode") or "none").lower()
            parts += [next((f"{word}开着" for word, value in _PRESET.items() if value == preset), preset)] if preset != "none" else []
        if raw == "off" and d.get("drying_minutes"):
            parts.insert(1, f"还在吹风防霉，约{d['drying_minutes']}分钟后自己停")
    elif kind == "cover" and d.get("position") is not None:
        parts.append(f"开度{d['position']}%")
    return "，".join(parts)


def _supports_setting(d: dict[str, Any], setting: str) -> bool:
    svcs, kind = d.get("supported_services") or {}, d.get("kind")
    if kind == "light":
        light_on = svcs.get("light.turn_on") or {}
        return (setting == "brightness" and "brightness_pct" in light_on) or (setting == "color_temp" and "color_temp_kelvin" in light_on)
    if kind == "climate":
        svc = {"temperature": "climate.set_temperature", "mode": "climate.set_hvac_mode", "fan_speed": "climate.set_fan_mode", "swing": "climate.set_swing_mode"}.get(setting)
        return bool(svc and svc in svcs)
    return kind == "cover" and setting == "position" and "cover.set_cover_position" in svcs


def _load_devices(backend: Any) -> tuple[list[dict[str, Any]], dict[str, Any] | None, list[dict[str, Any]]]:
    """The devices, an error if there is one, and what this person may not use, so that such a room is not called unknown."""
    res = backend.execute("home_lookup", {"limit": 1000, "with_closed_rooms": True})  # for the code only; the model sees just the devices concerned
    if not res.get("ok"):
        return [], res, []
    people = backend.person_registry

    store = getattr(backend, "device_store", None)
    me = people.find_person(backend.caller) if people is not None else None
    mine = store.nicknames(me.person_id) if store is not None and me is not None else {}

    def seen(d: dict[str, Any]) -> dict[str, Any]:
        # The caller's own words stand beside the aliases, only on devices this person may use.
        if called := tuple(n for n, eid in mine.items() if eid == d.get("entity_id")):
            d = {**d, "aliases": (*(d.get("aliases") or ()), *called), "nicknames": called}
        room = str(d.get("room") or "")
        shown = people.room_seen_by(backend.caller, room) if people is not None else room
        aliases = (*(d.get("room_aliases") or ()), *((shown,) if shown and shown != room else ()))
        return {**d, "seen_room": shown, "room_aliases": aliases}

    closed = res.get("closed_rooms") or []
    mine = {n: eid for n, eid in mine.items() if eid not in {d.get("entity_id") for d in closed}}
    return [seen(d) for d in res.get("devices") or []], None, [seen(d) for d in closed]


def own_words(devices: list[dict[str, Any]], args: dict[str, Any], said: str) -> dict[str, Any]:
    """An order in the person's own word for a device is for that device, in whatever room it is."""
    heard = [(d, str(n)) for d in devices for n in d.get("nicknames") or () if _plain(n) in _plain(said)]
    words = [w.strip() for w in re.split("[、，,]", str(args.get("device") or "")) if w.strip() not in ("", _NOT_SAID)]
    if not heard or not words:
        return args
    alone = len(words) == 1 and len(heard) == 1  # 小冰 written down as 空调
    meant = [next((d for d, n in heard if _plain(w) in _plain(n) or _plain(n) in _plain(w) or (alone and _KIND_WORDS.get(w) == d.get("kind"))), None) for w in words]
    if not all(meant):
        return args
    rooms = {str(d["room"]) for d in meant}
    return {**args, "room": rooms.pop() if len(rooms) == 1 else _NOT_SAID, "device": "、".join(str(d["name"]) for d in meant)}


def reachable_devices(backend: Any) -> list[dict[str, Any]]:
    return _load_devices(backend)[0]


def _is_denied(backend: Any, query: dict[str, Any]) -> bool:
    person = backend.person_registry.person_named_in(str(query.get("room") or "")) if backend.person_registry is not None else None
    res = backend.execute("home_lookup", {**query, "room": person.default_room} if person is not None and person.default_room else query)
    return bool(res.get("ok") and "没有权限" in str(res.get("note") or ""))


def _match_room(backend: Any, devices: list[dict[str, Any]], said: str) -> list[dict[str, Any]]:
    """A room by its name or other names, or the room of the person who was named (names are real names by now)."""
    def norm(text: Any) -> str:
        text = "".join(str(text or "").lower().split()).replace("的", "")
        return re.sub(r"[1-9](?=楼)", lambda m: "一二三四五六七八九"[int(m[0]) - 1], text)

    wanted = norm(said)
    if not wanted:
        return []
    people = backend.person_registry
    full = lambda n: people.real_names(backend.caller, n)[0] if people is not None else n  # as was done to what was said
    names = {d["entity_id"]: [norm(v) for n in (d.get("room"), *(d.get("room_aliases") or ())) if n for v in (n, full(n))] for d in devices}
    whole = people.find_person(re.sub(r"(房间|房|屋)$", "", wanted)) if people is not None else None  # 志明 is his bedroom, not his bathroom too
    hits = [d for d in devices if wanted in names[d["entity_id"]] or (whole is not None and whole.default_room and d.get("room") == whole.default_room)] or [d for d in devices if any(wanted in n for n in names[d["entity_id"]])]
    if hits or backend.person_registry is None:
        return hits
    person = backend.person_registry.person_named_in(backend.caller if _OWN_ROOM.fullmatch(wanted) else said)
    return [d for d in devices if person is not None and d.get("room") == person.default_room]


def _is_area(devices: list[dict[str, Any]], said: str) -> bool:
    """二楼 takes in every room whose name begins with it; 南房 may be one of two rooms."""
    area = re.sub(r"[1-9](?=楼)", lambda m: "一二三四五六七八九"[int(m[0]) - 1], said).replace("的", "")
    return bool(devices) and all(any(str(n).startswith(area) for n in (d.get("room"), *(d.get("room_aliases") or ()))) for d in devices)


def _match_heard(backend: Any, devices: list[dict[str, Any]], said: str) -> list[dict[str, Any]]:
    """散的房间 and 三楼南房: by sound and with words left out. The devices of every room it could be."""
    people = backend.person_registry
    rooms = {str(d.get("room") or ""): d.get("room_aliases") or () for d in devices}
    fits: dict[str, int] = {}
    for room, aliases in rooms.items():
        floor = room[:2] if room[1:2] == "楼" else ""
        living = [f"{n}房间" for p in (people.living_in(room) if people is not None else ()) for n in people.names_of(p)]
        fits[room] = max(likeness(said, name) for name in (room, *aliases, *living, *(f"{floor}{n}" for n in living)))
    best = max(fits.values(), default=0)
    return [d for d in devices if best and fits[str(d.get("room") or "")] == best]


def _match_by_name(backend: Any, devices: list[dict[str, Any]], said: str) -> tuple[list[dict[str, Any]], str]:
    """灯带 by its name, 洗手盆灯 by the words before the kind, 客厅灯 by the room before the kind."""
    q = said.lower()

    def names(d: dict[str, Any]) -> list[str]:
        return [str(n).strip().lower().replace("的", "") for n in (d.get("name"), *(d.get("aliases") or ()))]

    hits = [d for d in devices if q in names(d)] or [d for d in devices if any(q in n for n in names(d))]
    if hits:  # 书桌上面的灯 may be two lamps; without the kind it stays open which one is meant
        return hits, next((domain for word, domain in _KIND_WORDS.items() if q.endswith(word) and all(d.get("kind") == domain for d in hits)), "")
    for word, domain in sorted(_KIND_WORDS.items(), key=lambda pair: -len(pair[0])):
        if q.endswith(word):
            before = q[: -len(word)]
            of_kind = [d for d in devices if d.get("kind") == domain]
            hits = [d for d in of_kind if any(before in n for n in names(d))] or _match_room(backend, of_kind, before)
            return hits, domain
    return [], ""


def _elsewhere(backend: Any, devices: list[dict[str, Any]], name: str, room: str) -> dict[str, Any] | None:
    """The thing asked for is not in that room but somewhere else: ask, since it may be another person's."""
    there = list(dict.fromkeys(_label(d) for d in _match_by_name(backend, devices, name)[0])) if name else []
    return _missing(f"{'您房间' if _OWN_ROOM.fullmatch(room) else room}没有“{name}”，是不是指{'、'.join(there)}", there) if there else None


def _resolve_targets(backend: Any, args: dict[str, Any], action: str, setting: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    said = str(args.get("room") or "").strip()
    rooms = [] if said in ("", _NOT_SAID) else [r for r in _SPLIT_ROOMS.split(said) if r]
    only_generic_room = bool(rooms) and all(_JUST_A_ROOM.fullmatch(r) for r in rooms)
    rooms = [r for r in rooms if not _JUST_A_ROOM.fullmatch(r)]
    if args.get("whose") and not rooms:  # a person's things are in that person's room
        people = backend.person_registry
        rooms = [f"{who}房间" if people is not None and people.person_named_in(who) else who for who in _SPLIT_ROOMS.split(str(args["whose"])) if who]
    name = str(args.get("device") or "").strip().replace("的", "")
    name = re.sub(r"^(全部|所有)(?=.)", "", name)  # 全部冷气
    domain, everything = _KIND_WORDS.get(name, ""), name in _WHOLE_HOME
    kind = _DOMAIN_TO_KIND.get(domain, "")
    name = "" if domain or everything or name == _NOT_SAID else name
    all_devs, err, closed = _load_devices(backend)
    if err is not None:
        return [], {"ok": False, "error": err.get("error") or "查不到设备状态。"}
    avail_rooms = sorted({str(d["seen_room"]) for d in all_devs if d.get("room")})

    if _WHOLE_HOME.intersection(rooms):
        pool = list(all_devs)
    elif rooms:
        seen: dict[str, dict[str, Any]] = {}
        bad: list[str] = []
        for room in rooms:
            room_hits = _match_room(backend, all_devs, room)
            hits = room_hits or [d for d in all_devs if any(room in str(n) for n in (d.get("name"), *(d.get("aliases") or ())))]  # 电脑桌的灯
            if not room_hits and domain and hits and not any(d.get("kind") == domain for d in hits):
                hits = []
            heard = [] if hits or _match_room(backend, closed, room) else _match_heard(backend, [*all_devs, *closed], room)
            could_be = list(dict.fromkeys(d["seen_room"] for d in hits or heard))
            if len(could_be) > 1 and not _is_area(hits, room):
                return [], _missing(f"“{room}”是哪一间：{'、'.join(could_be)}", could_be)
            hits = hits or [d for d in heard if d in all_devs]
            if not hits and not heard and not _match_room(backend, closed, room):
                bad.append(f"没有“{room}”这个房间（可用的房间：{'、'.join(avail_rooms)}）")
                continue
            if not hits:
                shut = {d["seen_room"]: None for d in heard or _match_room(backend, closed, room)}
                bad.append(f"对方没有权限查看或使用{'、'.join(shut) or room}的设备，这是家里定好的，再查也一样")
            seen.update({d["entity_id"]: d for d in hits})
        if bad:
            return [], _elsewhere(backend, all_devs, name, "、".join(rooms)) or {"ok": False, "error": f"没有改动任何设备。{'；'.join(bad)}。如果是房间名或翻译不对，请直接换用上面正确的中文名再调用一次工具；真的没有才告诉对方。"}
        pool = list(seen.values())
    elif name and not (only_generic_room and str(backend.default_room() or "").strip()):
        # No room said is the own room; only what is not there is looked for in the whole home.
        own_room = _match_room(backend, all_devs, str(backend.default_room() or ""))
        pool = own_room if _match_by_name(backend, own_room, name)[0] else list(all_devs)
    else:
        default_room = str(backend.default_room() or "").strip()
        if not default_room:
            return [], _missing(f"哪个房间（可选：{'、'.join(avail_rooms)}）", avail_rooms)
        pool = _match_room(backend, all_devs, default_room)
        if domain and not any(d.get("kind") == domain for d in pool):
            others = [d for d in all_devs if d.get("kind") == domain]
            if others:
                names = [_label(d) for d in others]
                return [], _missing(f"{default_room}没有{kind}，您是指哪个：{'、'.join(names)}", names)
            return [], {"ok": False, "error": f"没有找到{kind}。"}

    room_pool, inferred_domain = pool, ""
    if domain:
        pool = [d for d in pool if d.get("kind") == domain]
        if not pool and not name:
            there = "、".join(dict.fromkeys(str(d.get("name")) for d in room_pool))
            return [], {"ok": False, "error": f"没有{kind}，什么都没有动。{'这里' if rooms else '家里'}有：{there}。如果是名字或翻译不对，请直接换用上面正确的中文名再调用一次工具；真的没有才告诉对方。"}
    if name:
        hits, inferred_domain = _match_by_name(backend, pool, name)
        if not hits and domain:
            q = name.lower()
            hits = [d for d in room_pool if str(d.get("name") or "").strip().lower() == q or any(str(a).strip().lower() == q for a in (d.get("aliases") or ()))]
            inferred_domain = str(hits[0].get("kind") or "") if hits else ""
        if not hits and rooms and all(_OWN_ROOM.fullmatch(r) for r in rooms):  # my extractor fan is in my bathroom
            me = backend.person_registry.find_person(backend.caller) if backend.person_registry is not None else None
            hits, inferred_domain = _match_by_name(backend, [d for d in all_devs if me is not None and d.get("owner") == me.canonical_name], name)
        if not hits:
            if rooms and (ask := _elsewhere(backend, all_devs, name, "、".join(rooms))):
                return [], ask
            denied = _is_denied(backend, {"name": name}) or any(_is_denied(backend, {"room": r, "name": name}) for r in rooms if r not in _WHOLE_HOME)
            denied = denied or any(name.endswith(kw) and len(name) > len(kw) and _is_denied(backend, {"room": name[: -len(kw)].rstrip("的").strip()}) for kw in _KIND_WORDS)
            return [], {"ok": False, "error": f"{name}：没有权限查看或控制。" if denied else f"没有找到“{name}”，什么都没有动。{'这里' if rooms else '家里'}有：{'、'.join(dict.fromkeys(str(d.get('name')) for d in pool))}。如果是名字或翻译不对，请直接换用上面正确的中文名再调用一次工具；真的没有才告诉对方。"}
        in_rooms = list(dict.fromkeys(str(d["seen_room"]) for d in hits))
        if not rooms and len(in_rooms) > 1:  # 射灯, which half the home has
            return [], _missing(f"是哪一间的“{name}”：{'、'.join(in_rooms)}", in_rooms)
        if len({_label(d) for d in hits}) > 1 and not (domain or inferred_domain):  # two lamps with one name go together
            names = [_label(d) for d in hits]
            return [], _missing(f"是哪一个：{'、'.join(names)}", names)
        pool = hits

    if everything and action in ("on", "off"):
        return pool, None
    if action != "look" and not (domain or inferred_domain) and not name and len(pool) > 1:
        pool = [d for d in pool if _supports_setting(d, setting)] or pool if setting else pool
        if len(pool) > 1:
            names = [_label(d) for d in pool]
            return [], _missing(f"要操作哪个设备：{'、'.join(names)}", names)
    return pool, None


def _pick_mode(value: str, allowed: list[str], mapping: dict[str, str]) -> str | None:
    target = mapping.get(value, value).lower()
    return next((m for m in allowed if m.lower() == target), None)

def _speeds(modes: Any) -> list[str]:
    """The machine's own speeds from slow to fast; the first is 1."""
    return [m for name in _FAN_ORDER for m in modes or [] if str(m).lower() == name]

def _speed_numbers(modes: Any) -> str:
    speeds = _speeds(modes)
    automatic = ["0 自动"] if any(str(m).lower() == "auto" for m in modes or []) else []
    return "、".join([*automatic, *(f"{i} {_FAN_LABELS[m.lower()].removeprefix('风速')}" for i, m in enumerate(speeds, 1))])

def _wind_label(mode: Any, modes: Any) -> str:
    label = _FAN_LABELS.get(str(mode).lower(), str(mode))
    speeds = [m.lower() for m in _speeds(modes)]
    return f"风速{speeds.index(str(mode).lower()) + 1}号（{label.removeprefix('风速')}）" if str(mode).lower() in speeds else label

def _pick_wind(value: str, allowed: list[str]) -> str | None:
    word = re.sub(r"风速|风|[档级号號度]", "", value)
    speeds = _speeds(allowed)
    if word.isdecimal() and int(word) > 0:
        return speeds[int(word) - 1] if int(word) <= len(speeds) else None
    return _pick_mode("自动" if word == "0" else word, allowed, _FAN_MODE)

def _choices(d: dict[str, Any], options: str, words: dict[str, str]) -> list[str]:
    offered = {str(m).lower() for m in d.get(options) or []}
    return [word for word, value in words.items() if value in offered]

def _pick_swing(value: str, allowed: list[str]) -> str | None:
    if value not in _SWING_OFF | _SWING_ON:
        return None
    return next((m for m in allowed if (m.lower() in ("off", "stop", "none")) == (value in _SWING_OFF)), None)

def _effective_setting(setting: str, kind: str, number: float | None, action: str) -> str:
    if setting:
        return setting
    if number is None and action not in ("up", "down"):
        return ""
    return {"climate": "temperature", "light": "brightness", "cover": "position"}.get(kind, "")


def _validate_temp(d: dict[str, Any], number: float) -> str:
    name = _label(d)
    lo = float(d["min_temp"]) if isinstance(d.get("min_temp"), (int, float)) else 10.0
    hi = float(d["max_temp"]) if isinstance(d.get("max_temp"), (int, float)) else 40.0
    if number < lo or number > hi:
        return f"{name}的温度只能在 {_clean_num(lo)} 到 {_clean_num(hi)} 度之间，没有改动"
    step = d.get("target_temp_step")
    if isinstance(step, (int, float)) and not isinstance(step, bool) and float(step) > 0:
        s = float(step)
        steps = (number - lo) / s
        if abs(steps - round(steps)) > 1e-6:
            opts = sorted({lo + k * s for k in (math.floor(steps), math.ceil(steps)) if lo <= lo + k * s <= hi})
            hint = "或".join(f"{_clean_num(v)}度" for v in opts)
            return f"{name}的温度只能按 {_clean_num(s)} 度一格调，不能设 {_clean_num(number)} 度，可设为 {hint}（没有改动）"
    return ""


def _build_set(d: dict[str, Any], setting: str, number: float | None, mode: str, *, power_on: bool = False) -> tuple[list[dict[str, Any]], str, str]:
    eid, name, kind, svcs = d["entity_id"], _label(d), str(d.get("kind") or ""), d.get("supported_services") or {}
    if kind in ("fan", "switch"):
        return [], f"{name}只支持开关，不支持调节这项参数", ""
    if kind == "light":
        light_on = svcs.get("light.turn_on") or {}
        if setting == "scene":
            return ([{"entity_id": eid, "service": "light.turn_on", "data": {"effect": mode}}], "", "") if mode in (d.get("effects") or ()) else ([], f"{name}没有这个模式", "")
        if setting == "color_temp":
            if "color_temp_kelvin" not in light_on:
                return [], f"{name}不支持调色温", ""
            return ([{"entity_id": eid, "service": "light.turn_on", "data": {"color_temp_kelvin": int(round(number))}}], "", "") if number is not None else ([], "", f"{name}要调到多少K色温")
        if "brightness_pct" not in light_on:
            return ([{"entity_id": eid, "service": "light.turn_on"}], "", "") if power_on else ([], f"{name}只支持开关，不支持调亮度", "")
        return ([{"entity_id": eid, "service": "light.turn_on", "data": {"brightness_pct": int(round(number))}}], "", "") if number is not None else ([], "", f"{name}要调到百分之多少亮度")
    if kind == "cover":
        return ([{"entity_id": eid, "service": "cover.set_cover_position", "data": {"position": int(round(number))}}], "", "") if number is not None else ([], "", f"{name}要开到百分之多少")
    if kind == "climate":
        if setting == "temperature":
            if number is None:
                return [], "", f"{name}要调到几度"
            bad = _validate_temp(d, number)
            return ([], bad, "") if bad else ([{"entity_id": eid, "service": "climate.set_temperature", "data": {"temperature": _clean_num(number)}}], "", "")
        if setting == "mode":
            chosen, svc, field = _pick_mode(mode, list(d.get("hvac_modes") or []), _HVAC_MODE), "climate.set_hvac_mode", "hvac_mode"
            if not chosen and (preset := _pick_mode(mode, list(d.get("preset_modes") or []), _PRESET)):
                chosen, svc, field = preset, "climate.set_preset_mode", "preset_mode"
            said, have = f"“{mode}”模式", [*_choices(d, "hvac_modes", _HVAC_MODE), *_choices(d, "preset_modes", _PRESET)]
        elif setting == "fan_speed":
            chosen, svc, field = _pick_wind(mode, list(d.get("fan_modes") or [])), "climate.set_fan_mode", "fan_mode"
            said, have = f"“{mode}”风速，风速要填号码", [_speed_numbers(d.get("fan_modes"))]
        elif setting == "swing":
            chosen, svc, field = _pick_swing(mode, list(d.get("swing_modes") or [])), "climate.set_swing_mode", "swing_mode"
            said, have = f"扇叶“{mode}”", ["摆动", "固定"] if d.get("swing_modes") else []
        else:
            return [], f"{name}不支持调节这个参数", ""
        if chosen:
            return [{"entity_id": eid, "service": svc, "data": {field: chosen}}], "", ""
        return [], f"{name}没有{said}" + (f"，只有：{'、'.join(have)}" if have else ""), ""
    return [], f"{name}不支持调节这个参数", ""


def _build_relative(d: dict[str, Any], action: str, setting: str, number: float | None) -> tuple[list[dict[str, Any]], str, str]:
    eid, name, kind = d["entity_id"], _label(d), str(d.get("kind") or "")
    state, sign = str(d.get("state") or "").lower(), (1.0 if action == "up" else -1.0)
    if kind in ("fan", "switch"):
        return [], f"{name}只支持开关，不支持调节大小", ""
    if kind == "climate":
        if setting == "fan_speed":
            modes = list(d.get("fan_modes") or [])
            ordered = [m for m in _FAN_ORDER if any(x.lower() == m for x in modes)]
            by_low = {x.lower(): x for x in modes}
            cur = str(d.get("fan_mode") or "").lower()
            if cur not in ordered:
                return [], "", f"{name}现在是{_FAN_LABELS.get(cur, cur or '未知')}，要调到哪一档"
            idx = ordered.index(cur)
            nxt = max(0, min(len(ordered) - 1, idx + int(sign) * (int(round(number)) if number and number >= 1 else 1)))
            return ([], f"{name}风速已经是{'最高档' if sign > 0 else '最低档'}了，没有改动", "") if nxt == idx else ([{"entity_id": eid, "service": "climate.set_fan_mode", "data": {"fan_mode": by_low[ordered[nxt]]}}], "", "")
        if state == "off" or d.get("temperature") is None:
            return [], "", f"{name}现在是关着的，要开到几度"
        cur, step = float(d["temperature"]), d.get("target_temp_step")
        if number is not None:
            delta = number
        elif isinstance(step, (int, float)) and not isinstance(step, bool) and float(step) > 0:
            delta = float(step)
        else:
            return [], "", f"{name}要调几度（当前 {_clean_num(cur)} 度）"
        target = cur + sign * delta
        bad = _validate_temp(d, target)
        return ([], bad, "") if bad else ([{"entity_id": eid, "service": "climate.set_temperature", "data": {"temperature": _clean_num(target)}}], "", "")
    if kind == "light":
        light_on = (d.get("supported_services") or {}).get("light.turn_on") or {}
        if setting == "color_temp":
            if "color_temp_kelvin" not in light_on:
                return [], f"{name}不支持调色温", ""
            low, high = d.get("kelvin_range") or (0, math.inf)
            return ([{"entity_id": eid, "service": "light.turn_on", "data": {"color_temp_kelvin": int(max(low, min(high, round(float(d["color_temp_kelvin"]) + sign * number))))}}], "", "") if (number is not None and d.get("color_temp_kelvin") is not None) else ([], "", f"{name}色温要调多少K")
        if "brightness_pct" not in light_on:
            return [], f"{name}只支持开关，不支持调亮度", ""
        if number is None:
            return [], "", f"{name}要{'调亮' if sign > 0 else '调暗'}多少百分比，或调到百分之多少"
        if state == "off" or d.get("brightness_pct") is None:
            return [], "", f"{name}现在是关着的，要开到百分之多少亮度"
        return [{"entity_id": eid, "service": "light.turn_on", "data": {"brightness_pct": max(1, min(100, int(round(float(d["brightness_pct"]) + sign * number))))}}], "", ""
    if kind == "cover":
        if number is None:
            return [], "", f"{name}要{'拉开' if sign > 0 else '关小'}百分之多少"
        if d.get("position") is None:
            return [], "", f"不知道{name}当前位置，要开到百分之多少"
        return [{"entity_id": eid, "service": "cover.set_cover_position", "data": {"position": max(0, min(100, int(round(float(d["position"]) + sign * number))))}}], "", ""
    return [], f"{name}不支持相对调节", ""


def _build_calls(d: dict[str, Any], action: str, setting: str, number: float | None, words: dict[str, str]) -> tuple[list[dict[str, Any]], list[str], str]:
    """One device can get several orders at once: 22度，风速中，扇叶固定."""
    eid, name, kind, state = d["entity_id"], _label(d), str(d.get("kind") or ""), str(d.get("state") or "").lower()
    if state == "offline":
        return [], [f"{name}目前离线，无法控制"], ""
    if setting == "fan_speed" and action in ("on", "set") and number is not None:  # 2号
        words, number, setting = {"fan_speed": str(_clean_num(number)), **words}, None, ""
    if action in ("up", "down"):
        words = {k: v for k, v in words.items() if k != setting}
    if action == "off" and "swing" in words:
        words, action = {"swing": "关"}, "set"
    if action == "off" and "none" in (d.get("preset_modes") or ()) and _pick_mode(words.get("mode", ""), d["preset_modes"], _PRESET):
        return [{"entity_id": eid, "service": "climate.set_preset_mode", "data": {"preset_mode": "none"}}], [], ""  # 强力关掉 leaves the unit running
    if setting == "scene":
        calls, err, missing = _build_set(d, setting, None, words.get("mode", ""))
        return calls, [err] if err else [], missing
    if action == "off":
        return [{"entity_id": eid, "service": "cover.close_cover" if kind == "cover" else f"{eid.split('.')[0]}.turn_off"}], [], ""
    if action == "on" and number is None and not words:
        return [{"entity_id": eid, "service": "cover.open_cover" if kind == "cover" else f"{eid.split('.')[0]}.turn_on"}], [], ""

    targets: list[dict[str, Any]] = []
    errors: list[str] = []
    missing = ""
    eff = _effective_setting(setting, kind, number, action)
    if number is not None or action in ("up", "down") or not words:
        if action in ("up", "down"):
            targets, err, missing = _build_relative(d, action, eff, number)
        else:
            targets, err, missing = _build_set(d, eff, number, "", power_on=(action == "on" and kind == "light"))
        errors += [err] if err else []
    for what, word in words.items():
        calls, err, _ = _build_set(d, what, None, word)
        targets += calls
        errors += [err] if err and err not in errors else []
    only_swing = action == "on" and number is None and set(words) == {"swing"}
    special = any(t["service"] == "climate.set_preset_mode" for t in targets)
    turns_on = action == "on" or (action == "set" and (eff == "temperature" or "fan_speed" in words or special))  # 开到22度 or 风速1号 is not meant for later
    if targets and kind == "climate" and state == "off" and turns_on and not only_swing and ("mode" not in words or special):
        targets.insert(0, {"entity_id": eid, "service": "climate.turn_on"})
    return targets, errors, missing

def _describe_done(item: dict[str, Any], d: dict[str, Any]) -> str:
    svc, data = str(item.get("service") or ""), item.get("data") or {}
    still_off = "（当前仍关着，未开机）" if svc.startswith("climate.set_") and str(item.get("state") or "").lower() == "off" else ""
    if svc == "climate.set_temperature" and "temperature" in data:
        return f"已设到{_clean_num(float(data['temperature']))}度" + still_off
    simple = {"climate.set_hvac_mode": ("hvac_mode", lambda v: f"已设为{_STATE_LABELS.get(str(v).lower(), v)}"), "climate.set_fan_mode": ("fan_mode", lambda v: f"已设为{_wind_label(v, d.get('fan_modes'))}"), "climate.set_swing_mode": ("swing_mode", lambda v: "摆风已关" if str(v).lower() == "off" else "摆风已开"), "light.turn_on": ("brightness_pct", lambda v: f"已开到亮度{v}%"), "cover.set_cover_position": ("position", lambda v: f"已设到开度{v}%")}
    if svc == "light.turn_on" and data:
        was = d.get("brightness_pct")
        told = [f"亮度已{f'从{was}%' if was is not None else ''}调到{data['brightness_pct']}%"] if "brightness_pct" in data else []
        if (white := data.get("color_temp_kelvin")) is not None:
            before = d.get("color_temp_kelvin")
            told.append(f"色温已从{before}K调到{white}K，光更{'暖' if white < before else '白'}了" if before and before != white else f"已调到{_white(white)}")
        return "，".join(told + ([f"已换成{data['effect']}"] if "effect" in data else []))
    if svc == "climate.set_preset_mode":
        called = {value: word for word, value in _PRESET.items()}
        now = called.get(str(data.get("preset_mode")))
        return f"{now}已打开" if now else f"{called.get(str(d.get('preset_mode')), '这个功能')}已关掉，冷气照常开着"
    if svc in simple and simple[svc][0] in data:
        return simple[svc][1](data[simple[svc][0]]) + still_off
    return "已打开" if svc.endswith((".turn_on", ".open_cover")) else ("已关闭" if svc.endswith((".turn_off", ".close_cover")) else "已完成")


def home_look_tool(backend: Any) -> dict[str, Any]:
    """Asking and doing are two tools, as in Home Assistant's own interface for language models."""
    schema = home_tool(backend)["input_schema"]
    wanted = {key: schema["properties"][key] for key in ("room", "device")}
    return {
        "name": "home_look",
        "description": "查看家里设备现在的状态，只看不动：开着吗、几度、哪些开着。",
        "input_schema": {**schema, "properties": wanted, "required": list(wanted)},
    }


def _read_order(args: dict[str, Any]) -> tuple[str, float | None, dict[str, str]]:
    setting, number = str(args.get("setting") or "").strip().lower(), _as_number(args.get("number"))
    said = {"mode": args.get("mode"), "fan_speed": args.get("wind"), "swing": args.get("swing")}
    if setting == "fan_speed" and number is None and not said["fan_speed"]:  # 风速 with 最小 written under number or mode
        said = {"fan_speed": args.get("number") or args.get("mode"), "swing": args.get("swing")}
    if args.get("part") in _PRESET:  # 强力关掉 came as the unit itself off, without the word
        said["mode"] = args["part"]
    words = {what: word for what, raw in said.items() if (word := str("" if raw is None else raw).strip()) not in ("", _NOT_SAID)}
    return setting, number, words


def _find_devices(backend: Any, args: dict[str, Any], action: str, setting: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """The devices an order is about, or what to answer when that is not clear."""
    found: dict[str, dict[str, Any]] = {}
    for one in [d for d in re.split("[、，,]", str(args.get("device") or "")) if d.strip()] or [""]:  # 灯、抽风机
        hits, early = _resolve_targets(backend, {**args, "device": one}, action, setting)
        if early is not None:
            return [], early
        found.update({d["entity_id"]: d for d in hits})
    asked = list(found.values())
    for one in [d.strip().replace("的", "") for d in re.split("[、，,]", str(args.get("keep") or "")) if d.strip() not in ("", _NOT_SAID)]:
        everything = list(found.values())
        hits = _match_by_name(backend, everything, one)[0] or _match_room(backend, everything, one)
        if not hits and len(everything) > 1 and not _match_by_name(backend, _load_devices(backend)[0], one)[0]:
            return [], _missing(f"要留着的“{one}”是哪一个：{'、'.join(_label(d) for d in everything)}", [_label(d) for d in everything])
        for d in hits:
            found.pop(d["entity_id"], None)
    if asked and not found:
        if action != "on":
            return [], {"ok": False, "error": "要操作的就是要留着的那几样，什么都没有动。"}
        # 留床头灯就好 came as 床头灯 on and to be left alone, both at once: left alone is what was said.
        left = [f"{_label(d)}（{_describe_state(d)}）" for d in asked]
        return [], {"ok": True, "changed": False, "left_alone": left, "note": "这几样照对方说的留着，没有动。别的设备这次也都没有动，对方要关的还要另外下指令。"}
    return list(found.values()), None if found else {"ok": False, "error": "没有找到这样的设备。"}


def _is_mould(args: dict[str, Any]) -> bool:
    return args.get("part") == "防霉"  # the model's choice in the form, offered only where a unit has that switch


def _run_mould(backend: Any, args: dict[str, Any], action: str) -> dict[str, Any]:
    """The mould drying is a function of an air conditioner: its own switch is turned, the unit itself is left as it is."""
    device = str(args.get("device") or "").replace("的", "").replace("防霉", "").strip() or "冷气"
    matched, early = _find_devices(backend, {**args, "device": device}, "look", "")
    if early is not None:
        return early
    units = [d for d in matched if d.get("kind") == "climate"]
    have = [d for d in units if d.get("mold_proof")]
    lack = [f"{_label(d)}没有防霉功能" for d in units if not d.get("mold_proof")]
    if not have:
        return {"ok": False, "error": f"{'；'.join(lack) or '只有冷气才有防霉功能'}，什么都没有动。请如实告诉对方。"}
    if action not in ("on", "off"):
        return _missing("防霉要打开还是关掉")
    switches = {f"switch.{d['entity_id'].partition('.')[2]}_mold_proof": d for d in have}
    res = backend.execute("home_control", {"targets": [{"entity_id": eid, "service": f"switch.turn_{action}"} for eid in switches]})
    done, already = [], []
    for item in res.get("controlled") or []:
        label = f"{_label(switches[item['entity_id']])}的防霉"
        if item.get("outcome") == "already":
            already.append(f"{label}（本来就{'开着' if action == 'on' else '关着'}）")
        else:
            done.append(f"{label}（已{'打开' if action == 'on' else '关掉'}）")
    failed = [str(item.get("message") or "操作失败") for item in res.get("failed") or []] + lack
    if not res.get("ok") and not res.get("failed"):
        failed.append(str(res.get("error") or "没有办成。"))
    # What it is now, in front: told only what happens after switching off, turning it on was answered as 关掉.
    meaning = "防霉现在是开着的，以后关机后会自己吹干一阵才停" if action == "on" else "防霉现在是关着的，从现在起关机就马上停，不再吹干"
    result: dict[str, Any] = {"ok": not failed, **({"done": done} if done else {}), **({"already": already} if already else {})}
    if done or already:
        result["note"] = meaning
    if failed:
        result["error"] = f"{'；'.join(failed)}。请如实告诉对方。"
    elif not done:
        result["changed"] = False
    return result


def plan_home(backend: Any, args: dict[str, Any]) -> dict[str, Any]:
    """The same order for later: `targets` for home_control and `what` in words. Nothing is switched."""
    args = own_words(_load_devices(backend)[0], args, str(backend.current_goal or ""))
    action = str(args.get("action") or "").strip().lower()
    setting, number, words = _read_order(args)
    if _is_mould(args):  # as a mode it would have switched the unit itself off at that time
        return {"ok": False, "error": "没有存：防霉功能不能定时。请如实告诉对方。"}
    matched, early = _find_devices(backend, args, action, setting)
    if early is not None:
        return early
    all_devs, _, _ = _load_devices(backend)
    targets, by_device, errors = [], [], []
    for d in matched:
        # Whatever it is doing now, by then it may be off: 冷气开到26度 has to switch it on as well.
        calls, failed, missing = _build_calls({**d, "state": "off"}, action, setting, number, words)
        if missing:
            return _missing(missing)
        targets += calls
        errors += failed
        if calls:
            then = {**d, "brightness_pct": None, "color_temp_kelvin": None}  # what it is now says nothing about that hour
            steps = "、".join(dict.fromkeys(_describe_done(call, then).replace("已", "") for call in calls))
            by_device.append((d, steps))
    if errors or not targets:
        return {"ok": False, "error": f"没有存：{'；'.join(errors) or '没有要做的事'}。请如实告诉对方。"}
    by_room_kind: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for dev in all_devs:
        by_room_kind.setdefault((str(dev.get("seen_room") or dev.get("room") or ""), str(dev.get("kind") or "")), []).append(dev)
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for d, steps in by_device:
        room = str(d.get("seen_room") or d.get("room") or "")
        grouped.setdefault((room, str(d.get("kind") or ""), steps), []).append(d)
    done: dict[str, list[str]] = {}
    for (room, kind, steps), devs in grouped.items():
        total = len(by_room_kind.get((room, kind), ()))
        if total >= 2 and len(devs) == total and kind in _KIND_MEASURE:
            label = f"{_room_prefix(room)}的 {total} {_KIND_MEASURE[kind]}" if room else f"{total} {_KIND_MEASURE[kind]}"
            done.setdefault(steps, []).append(label)
        else:
            done.setdefault(steps, []).extend(_label(d) for d in devs)
    return {"ok": True, "targets": targets, "what": "；".join(f"{'、'.join(names)}{steps}" for steps, names in done.items())}


def run_home(backend: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Run the HOME tool against backend's home_lookup and home_control handlers."""
    args = dark_is_off(args)
    action = str(args.get("action") or "").strip().lower()
    if action not in _ACTIONS:
        return {"ok": False, "error": "不支持这个操作。"}
    if args.get("one_of"):
        return _missing(f"是哪一个：{'、'.join(args['one_of'])}", args["one_of"])
    if args.get("absent"):
        return {"ok": False, "error": f"没有“{args['absent']}”，什么都没有动。已经拿原话对过真实的设备名单，换别的名字再试也一样。那里有：{'、'.join(args['has'])}。告诉对方没有这样东西，问是不是指别的。"}
    setting, number, words = _read_order(args)
    if _is_mould(args) and action != "look":
        return _run_mould(backend, args, action)
    if nothing_said := action == "set" and not setting and number is None and not words:
        action = "look"  # 有什么功能可以开 came as an order without any value
    matched, early = _find_devices(backend, args, action, setting)
    if early is not None:
        return early
    if action == "look":
        seen = [{"name": _label(d), "room": d["seen_room"], "state": _describe_state(d)} for d in matched]
        if len(matched) == 1 and matched[0].get("kind") == "climate":
            lo, hi = matched[0].get("min_temp"), matched[0].get("max_temp")
            degrees = f"温度：最低{_clean_num(lo)}度，最高{_clean_num(hi)}度；" if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) else ""
            seen[0]["can_be_set_to"] = f"{degrees}模式：{'、'.join([*_choices(matched[0], 'hvac_modes', _HVAC_MODE), *_choices(matched[0], 'preset_modes', _PRESET)])}；风速：{_speed_numbers(matched[0].get('fan_modes'))}"
        if len(matched) == 1 and matched[0].get("kind") == "light" and (scenes := [e for e in matched[0].get("effects") or () if not e.startswith(_NO_SCENE)]):
            seen[0]["can_be_set_to"] = f"亮度：1% 到 100%；色温：{'K 到 '.join(map(str, matched[0].get('kelvin_range') or ()))}K；模式：{'、'.join(scenes)}"
        return {"ok": True, "devices": seen, **({"note": "没有说要调成什么，所以什么都没有动。"} if nothing_said else {})}

    if action in ("up", "down"):  # 调亮一点 is about the lamps that are on
        matched = [d for d in matched if str(d.get("state")).lower() not in ("off", "offline")] or matched
    targets, pre_failed, by_eid = [], [], {d["entity_id"]: d for d in matched}
    for d in matched:
        calls, errors, miss_msg = _build_calls(d, action, setting, number, words)
        if miss_msg and len(matched) == 1 and not calls:
            return _missing(miss_msg)
        targets.extend(calls)
        pre_failed.extend([*errors, *([miss_msg] if miss_msg else [])])
    if not targets:
        return {"ok": False, "error": f"没有成功：{'；'.join(pre_failed) or '没有执行任何操作'}。请如实告诉对方。"}

    res = backend.execute("home_control", {"targets": targets})
    done, already, not_done, blowing = [], [], list(pre_failed), []
    for item in res.get("controlled") or []:
        eid = str(item.get("entity_id") or "")
        label = _label(by_eid[eid]) if eid in by_eid else str(item.get("name") or "设备")
        if item.get("outcome") == "already":
            state_txt = _describe_state(by_eid[eid]) if eid in by_eid else ""
            already.append(f"{label}（当前{state_txt}）" if state_txt else label)
        else:
            if action == "off" and by_eid.get(eid, {}).get("dries_after_off"):
                done.append(f"{label}（制冷停了）")
                blowing.append(label)
            else:
                done.append(f"{label}（{_describe_done(item, by_eid.get(eid, {}))}）")
    not_done.extend(str(item.get("message") or "").strip() or "操作失败" for item in res.get("failed") or [])
    if not res.get("ok") and not (res.get("failed") or []):
        not_done.append(str(res.get("error") or "没有办成。"))

    ok = bool(res.get("ok")) and not not_done
    if ok and not done and already:
        return {"ok": True, "changed": False, "already": already, "note": "本来就已经是这个状态，什么都没有改。"}
    result: dict[str, Any] = {"ok": ok, **({"where": f"只有{matched[0]['seen_room']}"} if len({d["seen_room"] for d in matched}) == 1 and len(matched) > 1 else {}), **({"done": done} if done else {}), **({"already": already} if already else {})}
    if blowing:
        result["not_stopped_yet"] = f"{'、'.join(blowing)}还在吹风：机器自己在防霉吹干，吹干了才停。请如实告诉对方。"
    if not_done:
        result.update(not_done=not_done, error=f"{'没有成功（未生效）' if not done and not already else '部分未成功'}：{'；'.join(not_done)}。请如实告诉对方。")
    return result
