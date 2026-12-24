"""Puts the training questions together. Run: python make_all.py <folder with the downloads> <out folder>

Public data: Amazon MASSIVE (CC BY 4.0, https://github.com/alexa/massive), NVIDIA When2Call (CC BY 4.0,
https://huggingface.co/datasets/nvidia/When2Call), Malay function calls (https://huggingface.co/datasets/mesolitica/chatgpt-malay-function-call),
Xiaomi IoT spec (https://github.com/xiaomi-research/iot_spec_llm). The last two name no licence: private use only.
"""

from __future__ import annotations

import ast
import collections
import glob
import json
import random
import re
import sys
from pathlib import Path
from typing import Any

import pyarrow.parquet
import yaml
from pypinyin import lazy_pinyin

import make_devices
import make_times
from formats import compact, device_system, intent_system

# The live texts themselves, read without starting the butler.
_LIVE = {t.id: ast.literal_eval(node.value) for node in ast.parse((Path(__file__).resolve().parent.parent / "butler/agent_tools.py").read_text(encoding="utf-8")).body if isinstance(node, ast.Assign) for t in node.targets if isinstance(t, ast.Name) and t.id in ("INTENTS", "CHAT")}
INTENTS, CHAT = _LIVE["INTENTS"], _LIVE["CHAT"]

COUNTS = {"device": 2600, "xiaomi": 250, "time": 1100, "intent": 1100, "tools": 450}
LANGS = {"zh-CN": "zh", "en-US": "en", "ms-MY": "ms"}
CALLED = re.compile(r"\b(olly|alexa|siri|google|bixby)\b|欧丽|欧力|小度|天猫精灵|小爱同学|小爱", re.I)
LIGHT = re.compile(r"灯|插座|插头|light|lamp|plug|socket|lampu|palam|soket", re.I)
REMIND = re.compile(r"提醒|叫我|叫醒|remind|alert me|ingatkan|peringat", re.I)
# Kinds of help the butler may get later. When one is on the list it is the answer, otherwise it cannot be done.
LATER = {
    "weather": ("天气：查天气、会不会下雨、气温", ("weather_query",)), "music": ("播放音乐、电台、有声书", ("play_music", "play_radio", "play_audiobook", "play_podcasts")),
    "news": ("查新闻、股票、汇率", ("news_query", "qa_stock", "qa_currency")), "traffic": ("路况、路线、火车和飞机票", ("transport_traffic", "transport_query", "transport_ticket")),
}
CANNOT = ("email_sendemail", "social_post", "takeaway_order", "transport_taxi")
PEOPLE = [("爸爸", "dad", "ayah"), ("妈妈", "mum", "mak"), ("弟弟", "my brother", "adik"), ("阿姨", "auntie", "makcik"), ("老板", "my boss", "bos saya"), ("美玲", "Mei Ling", "Mei Ling"), ("保安", "the guard", "pengawal")]
THINGS = [("鸡蛋", "eggs", "telur"), ("牛奶", "milk", "susu"), ("洗衣粉", "detergent", "sabun basuh"), ("垃圾袋", "garbage bags", "beg sampah"), ("白米", "rice", "beras")]
PAPERS = [("驾照", "driving licence", "lesen memandu"), ("护照", "passport", "pasport"), ("水费单", "water bill", "bil air"), ("保险单", "insurance policy", "polisi insurans"), ("洗衣机说明书", "washing machine manual", "manual mesin basuh"), ("报价单", "quotation", "sebut harga")]
TASTES = [("不吃辣", "doesn't eat spicy food", "tak makan pedas"), ("喜欢喝黑咖啡", "likes black coffee", "suka kopi o"), ("对花生过敏", "is allergic to peanuts", "alah kacang"), ("穿42号鞋", "wears size 42 shoes", "pakai kasut saiz 42")]
SAY = {
    "cannot": (["跟{p}说我到了", "告诉{p}今晚不回家吃饭", "帮我转告{p}明天早点来", "打电话给{p}", "帮我问{p}几点到", "发信息给{p}说我迟到", "帮我叫一辆车去机场", "上网查一下这个多少钱", "帮我订两张戏票", "通知{p}开会改时间"], ["tell {p} I have arrived", "call {p} for me", "message {p} that I'll be late", "book me a cab to the airport", "look up the price online"], ["bagitahu {p} saya dah sampai", "tolong telefon {p}", "hantar mesej kat {p} saya lambat", "tempah teksi pergi airport"]),
    "file": (["{f}在哪里", "把我的{f}发给我", "找一下{f}", "{f}什么时候到期", "把{f}删掉", "这个文件帮我存起来", "{f}上面写多少钱", "有没有{f}"], ["send me my {f}", "find the {f}", "when does my {f} expire", "save this file"], ["cari {f} saya", "hantar {f} kat saya", "bila {f} saya tamat tempoh"]),
    "memory": (["记住{p}{t}", "{p}喜欢吃什么", "你记得我{t}吗", "帮我记一下，我{t}", "我的喜好你记了什么", "忘掉{p}{t}这件事"], ["remember that {p} {t}", "what does {p} like to eat", "do you remember what I like"], ["ingat ya, {p} {t}", "{p} suka makan apa"]),
    "feedback": (["你刚才做错了", "你怎么又开错灯", "我叫你关冷气你没有关", "你回得太慢了，要改进", "这个不对，记下来", "你听错我的话了", "你刚刚明明没做还说做了", "把这个问题反馈上去"], ["you did it wrong", "that's not what I asked", "you turned off the wrong light", "note this as a problem"], ["awak buat salah tadi", "bukan itu yang saya minta", "salah lampu lah"]),
    "list": (["买{g}", "把{g}加进购物清单", "{g}买了", "购物清单有什么", "待办加一个洗车", "把{g}从清单拿掉", "{g}和纸巾要买", "清空购物清单"], ["add {g} to the shopping list", "what's on my shopping list", "I've bought the {g}", "remove {g} from the list"], ["tambah {g} dalam senarai", "senarai beli barang ada apa", "{g} dah beli"]),
    "home_look": (["冷气现在几度", "哪些灯还开着", "客厅的灯关了吗", "房间现在多少度", "家里有什么开着", "窗帘拉上了没有"], ["what's the aircon set to", "which lights are still on", "is the kitchen light off"], ["aircond sekarang berapa darjah", "lampu mana lagi buka", "lampu dapur dah tutup ke"]),
    "home": (["太热了，开冷气", "睡觉了，把灯关掉", "冷气太冷了，调高一点", "关灯带和床上面的灯", "都打开", "风扇开三档", "把全部灯关掉", "拉上窗帘"], ["it's too hot, turn on the aircon", "lights off please", "make it a bit cooler", "close the curtains"], ["panas lah, buka aircond", "tutup semua lampu", "kipas nombor tiga"]),
    "clock": (["几点了", "现在几点", "现在什么时间"], ["what time is it", "time now?"], ["pukul berapa sekarang", "dah jam berapa"]),
    "chat": (["今天很累", "今天好热啊", "我回来了", "晚安", "早安", "你会做什么", "你是谁", "谢谢你", "哈哈哈", "今天上班被骂了", "我考试过了！", "刚刚吃了很好吃的面", "明天就放假了好开心", "{p}今天心情不好", "你觉得我该换工作吗", "外面下大雨", "好无聊", "我有点不舒服", "你真聪明", "昨晚没睡好", "周末去了海边，很漂亮", "这部戏很好看", "好的", "没事了", "塞车塞了两个小时"], ["good morning", "I'm so tired today", "thanks", "what can you do", "who are you", "I passed my exam!", "it's raining so hard outside", "I'm bored", "never mind", "lol"], ["selamat pagi", "penat betul hari ini", "terima kasih", "awak boleh buat apa", "saya dah balik", "bosannya", "tak apa lah"]),
}
BEFORE = [("几点提醒您？", ["三点", "明天早上八点", "晚上九点半", "半小时后"], "reminder"), ("要提醒您什么？", ["喂猫", "关火", "去拿包裹"], "reminder"), ("哪一天？", ["星期五", "后天", "28号"], "calendar"), ("是客厅还是房间的灯？", ["房间", "客厅的", "两个都要"], "home"), ("要加什么进清单？", ["鸡蛋", "牛奶和面包"], "list"), ("房间的灯已经关了。", ["冷气也关", "再打开", "还有灯带"], "home"), ("好的，明天早上八点提醒您。", ["改成九点", "取消吧"], "reminder"), ("找到两份，要哪一份？", ["第一份", "最新那个"], "file"), ("好的，灯都关了。", ["谢谢", "好", "晚安"], "chat"), ("您今天辛苦了，早点休息。", ["嗯嗯", "你也是", "哈哈好"], "chat")]


def homophones() -> dict[str, list[str]]:
    """Characters that sound the same, from the public Chinese sentences: speech and pinyin typing mix these up."""
    seen = collections.Counter(c for line in _MASSIVE["zh"] for c in line["utt"] if "\u4e00" <= c <= "\u9fff")
    by_sound: dict[str, list[str]] = collections.defaultdict(list)
    for c, n in seen.items():
        if n >= 3:
            by_sound[lazy_pinyin(c)[0]].append(c)
    return by_sound


def misheard(text: str, r: random.Random) -> str:
    chars = list(text)
    places = [i for i, c in enumerate(chars) if len(set(_SOUNDS.get(lazy_pinyin(c)[0], [])) - {c, *_OPPOSITE}) > 0 and "\u4e00" <= c <= "\u9fff" and c not in _OPPOSITE]
    for i in r.sample(places, min(len(places), r.choice([1, 1, 2]))):
        chars[i] = r.choice([c for c in _SOUNDS[lazy_pinyin(chars[i])[0]] if c != chars[i] and c not in _OPPOSITE])
    return "".join(chars)


_OPPOSITE = set("开关左右前后上下大小高低一二三四五六七八九十零两百不没除只留亮暗冷暖")
_MASSIVE: dict[str, list[dict[str, Any]]] = {}
_SOUNDS: dict[str, list[str]] = {}


def intents(count: int, seed: int) -> list[dict[str, Any]]:
    r, pool = random.Random(seed), collections.defaultdict(list)
    for lang, lines in _MASSIVE.items():
        for line in lines:
            text, kind = " ".join(CALLED.sub("", line["utt"]).split()), line["intent"]
            name = None
            if kind.startswith("alarm_"):
                name = "reminder"
            elif kind in ("calendar_set", "calendar_remove", "calendar_query"):
                name = "reminder" if REMIND.search(text) else "calendar"
            elif kind.startswith("lists_"):
                name = "list"
            elif kind.startswith(("iot_hue", "iot_wemo")) and LIGHT.search(text):
                name = "home"
            elif kind == "datetime_query" and "[" not in line["annot_utt"]:
                name = "clock"
            elif kind == "general_greet":
                name = "chat"
            elif kind in CANNOT:
                name = "cannot"
            else:
                name = next((later for later, (_, kinds) in LATER.items() if kind in kinds), None)
            if name and len(text) >= (3 if lang == "zh" else 8):
                pool[name, lang].append(text)
    rows, seen = [], set()
    names = [*INTENTS, "home", "home", "home_look", "chat", "chat", "chat", *LATER]
    while len(rows) < count:
        name, lang = r.choice(names), r.choices(["zh", "en", "ms"], [60, 20, 20])[0]
        i = ("zh", "en", "ms").index(lang)
        if r.random() < .07:
            before, answers, name = r.choice(BEFORE)
            text, lang = f"管家上一句：{before}\n对方现在说：{r.choice(answers)}", "zh"
        elif name in SAY and (r.random() < .6 or not pool[name, lang]):
            text = r.choice(SAY[name][i])
            for key, words in (("{p}", PEOPLE), ("{g}", THINGS), ("{f}", PAPERS), ("{t}", TASTES)):
                text = text.replace(key, r.choice(words)[i])
        elif pool[name, lang]:
            text = r.choice(pool[name, lang])
        else:
            continue
        # Other tags, another order, some people have fewer tools: the descriptions have to be read, not the letters learned.
        tags = {k: v for k, v in INTENTS.items() if k in ("cannot", name) or r.random() < .9}
        if name in ("home", "home_look") and r.random() < .5:
            tags |= {k: INTENTS[k] for k in ("home", "home_look")}
        tags |= {k: v for k, (v, _) in LATER.items() if r.random() < (.75 if k == name else .3)}
        if name not in ("chat", "cannot") and r.random() < .06:
            tags.pop(name, None)
        answer = name if name in tags or name == "chat" else "cannot"
        if answer == "cannot" and name in ("clock", "feedback", "home", "home_look"):
            continue
        order = list(tags) if r.random() < .5 else r.sample(list(tags), len(tags))
        system, letters = intent_system({k: tags[k] for k in order}, CHAT)
        if (text, answer) in seen and r.random() < .8:
            continue
        seen.add((text, answer))
        rows.append({"task": "intent", "hard": answer, "lang": lang, "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}, {"role": "assistant", "content": letters[answer]}]})
    return rows


def xiaomi(folder: Path, count: int, seed: int) -> list[dict[str, Any]]:
    """Only where it agrees with this family: the room was said, or there is just one. Without a room Xiaomi takes the whole home."""
    kinds = {"空调": "冷气", "风扇": "风扇", "空气净化器": "空气净化器", "除湿机": "除湿机", "加湿器": "加湿器", "电视": "电视", "新风机": "新风机"}
    words = {"true": "on", "open": "on", "false": "off", "close": "off"}
    r, rows = random.Random(seed), []
    for path in sorted(glob.glob(str(folder / "d_*.jsonl"))):
        kind = next((v for k, v in kinds.items() if k in Path(path).name), None)
        if kind is None or "状态过滤" in path:  # those depend on what is already on; the curtains answer 左帘 with every curtain
            continue
        for line in open(path, encoding="utf-8"):
            item = json.loads(line)
            text = item["input"].split("\n")[0].strip()
            home = yaml.safe_load(item["instruction"].split("```YAML")[1].split("```")[0])
            actions = [a for part in json.loads(item["output"]) for a in part["actions"]]
            does = {words.get(str(p.get("value", "")).lower()) for a in actions for p in a["params"]}
            rooms, said = [], []
            for house in home:
                for room in house["房间列表"]:
                    devices = []
                    for d in room["设备列表"]:
                        ident, name, sort = re.match(r"ID=(x\d+),设备名=(.*),品类=(.*)", d["设备"]).groups()
                        chosen = any(a["device_id"] == ident for a in actions)
                        devices.append({"id": ident, "name": name, "kind": kind if chosen or sort == kind else sort})
                    rooms.append({"name": room["房间名"], "devices": devices})
                    if room["房间名"] in text:
                        said.append(room["房间名"])
            names = [x["name"] for x in rooms]
            if len(home) != 1 or len(does) != 1 or None in does or len(set(names)) < len(names) or not (len(said) == 1 or len(rooms) == 1):
                continue
            place = next(x for x in rooms if x["name"] == (said or names)[0])
            ids = [a["device_id"] for a in actions]
            if not set(ids) <= {d["id"] for d in place["devices"]}:
                continue
            system = device_system(rooms, r.choice(names) if said else names[0], {"冷气": make_devices.COOLER.format(top=30, wind=3), "风扇": "wind 1 到 3，3 最大", "窗帘": make_devices.LIMITS["窗帘"]})
            rows.append({"task": "device", "hard": "xiaomi", "lang": "zh", "devices": sum(len(x["devices"]) for x in rooms), "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}, {"role": "assistant", "content": compact([{"do": does.pop(), "ids": sorted(set(ids), key=lambda i: int(i[1:]))}])}]})
    r.shuffle(rows)
    return rows[:count]


_TYPES = {"str": "string", "int": "integer", "float": "number", "bool": "boolean", "dict": "object", "list": "array"}


def _tool(raw: str) -> dict[str, Any]:
    tool = json.loads(raw)
    schema = tool.get("parameters") or {}
    fields = {k: {**({"type": next((t for w, t in _TYPES.items() if str(v.get("type", "")).lower().startswith((w, t))), "string")}), "description": str(v.get("description", ""))} for k, v in (schema.get("properties") or {}).items()}
    return {"type": "function", "function": {"name": tool["name"], "description": tool.get("description", ""), "parameters": {"type": "object", "properties": fields, "required": schema.get("required") or tool.get("required") or []}}}


def tools(folder: Path, count: int, seed: int) -> list[dict[str, Any]]:
    """Calling (Salesforce xLAM, CC BY 4.0, https://huggingface.co/datasets/minpeter/xlam-function-calling-60k-parsed), asking and saying it cannot be done, with tools of other fields, so that nothing already learned is lost."""
    r, groups = random.Random(seed), collections.defaultdict(list)
    for line in open(folder / "w2c.jsonl", encoding="utf-8"):
        item = json.loads(line)
        said, answer = item["messages"][0]["content"], item["messages"][-1]["content"]
        if len(line) > 2600 or len(item["messages"]) != 2:
            continue
        try:
            offered = [_tool(t) for t in item["tools"]]
            if "<TOOLCALL>" in answer:
                calls = json.loads(re.search(r"<TOOLCALL>(.*)</TOOLCALL>", answer, re.S).group(1))
                calls = [c if isinstance(c, dict) else json.loads(c) for c in (calls if isinstance(calls, list) else [calls])]
                reply = {"role": "assistant", "content": "", "tool_calls": [{"type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls]}
                groups["call"].append((offered, said, reply))
            else:
                groups["ask" if "?" in answer else "cannot"].append((offered, said, {"role": "assistant", "content": answer}))
        except (ValueError, KeyError, AttributeError, TypeError):
            continue
    for line in open(folder / "ms.jsonl", encoding="utf-8", errors="ignore"):
        try:
            item = json.loads(line)
            said, answer = item["conversations"][0]["content"], item["conversations"][1]["content"]
            offered = [_tool(item["function_call"])]
            if len(line) > 2600:
                continue
            if answer.startswith("<functioncall>"):
                call = ast.literal_eval(answer.removeprefix("<functioncall>").strip())
                if call["name"] != offered[0]["function"]["name"] or not isinstance(call["arguments"], dict) or not set(call["arguments"]) <= set(offered[0]["function"]["parameters"]["properties"]):
                    continue
                groups["ms"].append((offered, said, {"role": "assistant", "content": "", "tool_calls": [{"type": "function", "function": {"name": call["name"], "arguments": call["arguments"]}}]}))
            else:
                groups["ms"].append((offered, said, {"role": "assistant", "content": answer}))
        except (ValueError, KeyError, SyntaxError, TypeError, IndexError, AttributeError):
            continue
    for item in pyarrow.parquet.read_table(folder / "xlam.parquet").slice(0, 12000).to_pylist():
        try:
            found = {k: json.loads(v) if isinstance(v, str) and v[:1] in "[{" else v for k, v in item.items()}
            offered = [t if "function" in t else {"type": "function", "function": t} for t in found["tools"]]
            said, reply = next(m for m in found["messages"] if m["role"] == "user"), next(m for m in found["messages"] if m["role"] == "assistant")
            calls = [{"type": "function", "function": {"name": c["function"]["name"], "arguments": json.loads(c["function"]["arguments"]) if isinstance(c["function"]["arguments"], str) else c["function"]["arguments"]}} for c in reply["tool_calls"]]
            if calls and len(json.dumps(offered)) < 2400:
                groups["call"].append((offered, said["content"], {"role": "assistant", "content": "", "tool_calls": calls}))
        except (ValueError, KeyError, TypeError, StopIteration):
            continue
    rows = []
    for name, share in (("call", .5), ("ask", .1), ("cannot", .1), ("ms", .3)):
        for offered, said, reply in r.sample(groups[name], min(len(groups[name]), round(count * share))):
            rows.append({"task": "tools", "hard": name, "lang": "ms" if name == "ms" else "en", "tools": offered, "messages": [{"role": "user", "content": said}, reply]})
    return rows


def main(downloads: Path, out: Path) -> None:
    for name, lang in LANGS.items():
        lines = [json.loads(x) for x in open(downloads / "massive/1.0/data" / f"{name}.jsonl", encoding="utf-8")]
        _MASSIVE[lang] = [x for x in lines if x["partition"] == "train"]
    _SOUNDS.update(homophones())
    rows = make_devices.samples(COUNTS["device"], 11, misheard) + xiaomi(downloads.parent / "mi", COUNTS["xiaomi"], 12) + make_times.samples(COUNTS["time"], 13) + intents(COUNTS["intent"], 14) + tools(downloads / "tools", COUNTS["tools"], 15)
    # The questions the finished model is judged by must not have been learned.
    exam = {re.sub(r"\W", "", x) for x in (out / "exam_sentences.txt").read_text(encoding="utf-8").splitlines() if x.strip()}
    kept = [row for row in rows if re.sub(r"\W", "", row["messages"][-2]["content"].split("对方说：")[-1].split("对方现在说：")[-1]) not in exam]
    r = random.Random(16)
    r.shuffle(kept)
    held = [row for i, row in enumerate(kept) if i % 25 == 0]
    train = [row for i, row in enumerate(kept) if i % 25]
    for name, part in (("train", train), ("dev", held)):
        with open(out / f"{name}.jsonl", "w", encoding="utf-8") as f:
            f.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in part)
    print("same as an exam sentence, left out:", len(rows) - len(kept))
    print(len(train), len(held), collections.Counter(x["task"] for x in kept), collections.Counter(x["lang"] for x in kept))
    print(collections.Counter(f"{x['task']}/{x['hard']}" for x in kept))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
