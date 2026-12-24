"""Homes and orders whose right answer is known, because the sentence is built from the answer.

Easy and hard orders as in MiCU (https://arxiv.org/html/2606.01099): one device; several, all but one, two things at
once, another room, a whole floor, a device that is not there, the same thing in several rooms.
Every home, person and device here is invented.
"""

from __future__ import annotations

import random
from typing import Any

try:
    from .formats import compact, device_system
except ImportError:
    from formats import compact, device_system

LIMITS = {
    "灯": "brightness 1 到 100，color_temp 2700 到 6500",
    "风扇": "wind 1 到 {fan}，{fan} 最大",
    "窗帘": "position 0 到 100，100 全开",
}
COOLER = "temperature 16 到 {top}，mode cool/dry/fan_only/auto，wind 1 到 {wind}，{wind} 最大，swing on/off"

# place: Chinese, English, Malay
PLACES = [
    ("床上面", "above the bed", "atas katil"), ("床头", "bedside", "tepi katil"), ("书桌", "study desk", "meja belajar"), ("左边电脑桌", "left computer desk", "meja komputer kiri"),
    ("右边电脑桌", "right computer desk", "meja komputer kanan"), ("门口", "doorway", "pintu"), ("窗口", "window", "tingkap"), ("衣柜", "wardrobe", "almari baju"), ("更衣区", "dressing area", "ruang salin"),
    ("镜子", "mirror", "cermin"), ("洗手盆", "sink", "sinki"), ("洗澡区", "shower", "tempat mandi"), ("马桶", "toilet", "mangkuk tandas"), ("餐桌", "dining table", "meja makan"), ("走道", "corridor", "laluan"),
    ("鞋柜", "shoe cabinet", "kabinet kasut"), ("沙发", "sofa", "sofa"), ("电视墙", "TV wall", "dinding TV"), ("阳台", "balcony", "balkoni"), ("炉灶", "stove", "dapur gas"), ("洗碗盆", "kitchen sink", "sinki dapur"),
    ("神台", "altar", "altar"), ("画", "painting", "lukisan"), ("楼梯口", "stairs", "tangga"), ("推拉门", "sliding door", "pintu gelangsar"), ("钢琴", "piano", "piano"), ("鱼缸", "fish tank", "akuarium"), ("书架", "bookshelf", "rak buku"),
]
LAMPS = [("灯", "light", "lampu"), ("射灯", "spotlight", "lampu sorot"), ("台灯", "table lamp", "lampu meja"), ("吊灯", "hanging lamp", "lampu gantung"), ("灯带", "light strip", "lampu jalur"), ("筒灯", "downlight", "lampu siling")]
KINDS = {
    "灯": (["灯", "全部灯", "所有的灯", "灯光"], ["lights", "all the lights"], ["lampu", "semua lampu"]),
    "冷气": (["冷气", "空调", "冷气机"], ["aircon", "air conditioner", "AC"], ["aircond", "penghawa dingin"]),
    "风扇": (["风扇", "电风扇"], ["fan"], ["kipas"]),
    "窗帘": (["窗帘"], ["curtains", "curtain"], ["langsir"]),
    "空气净化器": (["空气净化器", "净化器"], ["air purifier"], ["penulen udara"]),
    "电视": (["电视", "电视机"], ["TV"], ["TV", "televisyen"]),
    "抽风机": (["抽风机", "排气扇"], ["exhaust fan"], ["kipas ekzos"]),
    "除湿机": (["除湿机"], ["dehumidifier"], ["penyahlembap"]),
    "加湿器": (["加湿器"], ["humidifier"], ["pelembap udara"]),
    "热水器": (["热水器"], ["water heater"], ["pemanas air"]),
    "扫地机器人": (["扫地机器人", "扫地机"], ["robot vacuum"], ["robot vakum"]),
}
ROOMS = [
    (["二楼后房", "二楼朝后房间", "主卧"], "bed", "二楼"), (["二楼前房", "二楼朝前房间", "次卧"], "bed", "二楼"), (["一楼后房", "一楼朝后房间"], "bed", "一楼"), (["一楼前房", "一楼朝前房间"], "bed", "一楼"),
    (["客厅", "底楼客厅"], "living", "底楼"), (["厨房", "底楼厨房"], "kitchen", "底楼"), (["客房", "底楼客房"], "bed", "底楼"), (["洗衣间"], "small", "底楼"), (["停车间", "车房"], "small", "底楼"),
    (["底楼厕所"], "bath", "底楼"), (["二楼后房浴室", "主卧浴室"], "bath", "二楼"), (["一楼后房浴室"], "bath", "一楼"), (["家庭厅", "小客厅"], "living", "二楼"), (["书房"], "bed", "一楼"), (["楼梯间"], "small", "一楼"),
]
ROOM_WORDS = {"客厅": ("living room", "ruang tamu"), "厨房": ("kitchen", "dapur"), "客房": ("guest room", "bilik tetamu"), "洗衣间": ("laundry room", "bilik dobi"), "停车间": ("garage", "garaj"), "车房": ("garage", "garaj"), "家庭厅": ("family room", "ruang keluarga"), "书房": ("study room", "bilik bacaan"), "主卧": ("master bedroom", "bilik utama"), "楼梯间": ("staircase", "tangga")}
PEOPLE = [("爸爸", "dad", "ayah"), ("妈妈", "mum", "mak"), ("弟弟", "my brother", "adik"), ("姐姐", "my sister", "kakak"), ("哥哥", "my brother", "abang"), ("奶奶", "grandma", "nenek"), ("女朋友", "my girlfriend", "teman wanita saya"), ("老婆", "my wife", "isteri saya"), ("女儿", "my daughter", "anak saya")]
NAMES = ["志明", "美玲", "阿强", "小雯", "家豪", "慧仪", "国华", "丽君", "伟伦", "佩珊", "Kelvin", "Farah", "Aisyah", "Daniel"]
BRANDS = ["Star and moon shadow intelligent downlights {n}", "FAKT Scenario Smart Light Strip {n}", "Lemesh Color Temperature Lamp Ultra {n}", "Yeelight Ceiling {n}"]
FURNITURE = {
    "bed": [("冷气", .95), ("风扇", .7), ("窗帘", .6), ("空气净化器", .3), ("电视", .3), ("除湿机", .2), ("加湿器", .15)], "living": [("冷气", .85), ("风扇", .8), ("窗帘", .6), ("电视", .8), ("空气净化器", .4), ("扫地机器人", .4)],
    "kitchen": [("风扇", .6), ("抽风机", .6), ("冷气", .3)], "bath": [("抽风机", .7), ("热水器", .6)], "small": [("风扇", .3), ("抽风机", .2)],
}
SPOTS = {
    "bed": ["床上面", "床头", "书桌", "左边电脑桌", "右边电脑桌", "门口", "窗口", "衣柜", "更衣区", "画", "书架", "镜子", "钢琴", "阳台"], "living": ["走道", "沙发", "电视墙", "餐桌", "鞋柜", "门口", "窗口", "神台", "画", "鱼缸", "推拉门", "阳台"],
    "kitchen": ["炉灶", "洗碗盆", "餐桌", "推拉门", "窗口", "走道", "门口"], "bath": ["洗手盆", "洗澡区", "马桶", "镜子", "门口"], "small": ["门口", "窗口", "楼梯口", "画"],
}
PLACE = {p[0]: p for p in PLACES}
LAMP = {n[0]: n for n in LAMPS}
# Other ways to say a place, used only when the room has no lamp that is really called that.
SAME_PLACE = {"床上面": ["床头", "床"], "床头": ["床边", "床"], "左边电脑桌": ["左边书桌", "左边桌子"], "右边电脑桌": ["右边书桌", "右边桌子"], "书桌": ["桌子"], "洗手盆": ["洗脸盆"], "洗澡区": ["冲凉的地方"], "炉灶": ["煮饭那边"], "洗碗盆": ["水槽"], "餐桌": ["饭桌"], "走道": ["走廊"], "推拉门": ["拉门"], "更衣区": ["换衣服那边"], "衣柜": ["衣橱"]}


class Home:
    def __init__(self, r: random.Random, size: str) -> None:
        self.r = r
        count = {"s": r.randint(1, 3), "m": r.randint(4, 7), "l": r.randint(9, len(ROOMS))}[size]
        chosen = r.sample(ROOMS, count)
        if not any(kind == "bed" for _, kind, _ in chosen):
            chosen[0] = ROOMS[r.randrange(4)]
        self.rooms: list[dict[str, Any]] = []
        used: set[str] = set()
        for names, kind, floor in chosen:
            if (name := r.choice(names)) not in used:
                used.add(name)
                self.rooms.append({"name": name, "type": kind, "floor": floor, "who": "", "devices": []})
        beds = [room for room in self.rooms if room["type"] == "bed" and "客房" not in room["name"]] or self.rooms[:1]
        self.own = r.choice(beds) if r.random() < .93 else None
        people, names = r.sample(PEOPLE, len(PEOPLE)), r.sample(NAMES, len(NAMES))
        self.people = {}
        for room in beds:
            if room is not self.own and r.random() < .75 and people:
                person, name = people.pop(), names.pop()
                room["who"] = f"{person[0]} {name}" + (f" {names[-1]}" if r.random() < .3 else "")
                self.people[room["name"]] = (person, name)
        for room in self.rooms:
            self._furnish(room, size)
        devices = [d for room in self.rooms for d in room["devices"]]
        numbers = r.sample(range(1, len(devices) + r.choice([1, 40])), len(devices)) if r.random() < .5 else range(1, len(devices) + 1)
        for device, number in zip(devices, numbers):
            device["id"] = f"x{number}"
        self.devices = devices
        self.wind, self.fan, self.top = r.choice([3, 3, 4, 5, 7]), r.choice([3, 4, 5, 6]), r.choice([30, 30, 31, 32])

    def _furnish(self, room: dict[str, Any], size: str) -> None:
        r, devices = self.r, room["devices"]
        spots = r.sample(SPOTS[room["type"]], r.randint(1, min(len(SPOTS[room["type"]]), 8 if size != "l" else 10)))
        for spot in spots:
            place, lamp = PLACE[spot], r.choices(LAMPS, [5, 4, 1.2, 1, 1, 1])[0]
            # In the Mi Home app many lamps are named by the place alone; the kind stands in front of the list.
            style = r.random()
            name = spot if style < .25 and spot != "门口" else spot + ("上面" if style < .5 and not spot.endswith("面") else "") + lamp[0]
            many = r.randint(2, 6) if spot in ("走道", "电视墙") and r.random() < .5 else 1
            for n in range(many):
                devices.append({"kind": "灯", "name": name + (str(n + 1) if many > 1 else ""), "place": place, "lamp": lamp})
        if r.random() < .55:
            devices.append({"kind": "灯", "name": r.choice(["灯带", "房间灯带" if room["type"] == "bed" else "天花板灯带"]), "place": None, "lamp": LAMP["灯带"]})
        if size == "l" and r.random() < .35:
            brand = r.choice(BRANDS)
            devices.extend({"kind": "灯", "name": brand.format(n=n), "place": None, "lamp": LAMP["灯带"] if "Strip" in brand else None} for n in range(1, r.randint(2, 9)))
        for kind, chance in FURNITURE[room["type"]]:
            if r.random() < chance:
                devices.append({"kind": kind, "name": r.choice(["", "", room["name"]]) + r.choice(KINDS[kind][0][:2] if kind != "灯" else ["灯"]), "place": None, "lamp": None})
        r.shuffle(devices)

    def system(self) -> str:
        limits = {**{k: v.format(fan=self.fan) for k, v in LIMITS.items()}, "冷气": COOLER.format(top=self.top, wind=self.wind)}
        return device_system(self.rooms, self.own["name"] if self.own else None, limits)

    # What the words point at -------------------------------------------------------------------------------------------
    def where(self, room: dict[str, Any], lang: int) -> str:
        """How this person says that room; empty for their own room said without saying it."""
        r = self.r
        if room is self.own:
            return r.choices(["", ["我房间", "my room", "bilik saya"][lang]], [5, 1])[0]
        ways = [room["name"]] if lang == 0 else [ROOM_WORDS[k][lang - 1] for k in ROOM_WORDS if room["name"].endswith(k)]
        if room["name"] in self.people:
            person, name = self.people[room["name"]]
            ways += [[f"{person[0]}房间", f"{name}房间", f"{name}的房间", f"{name}房"] + [f"{room['who'].split()[-1]}房"] * (len(room["who"].split()) > 2), [f"{person[1]}'s room", f"{name}'s room"], [f"bilik {person[2]}", f"bilik {name}"]][lang]
        return r.choice(ways) if ways else ""

    def kind_in(self, room: dict[str, Any] | None, kind: str) -> list[dict[str, Any]]:
        return [d for d in (room["devices"] if room else self.devices) if d["kind"] == kind]

    def one(self, room: dict[str, Any], lang: int) -> tuple[str, list[dict[str, Any]]] | None:
        """One named device of a room, and every device those words fit."""
        r = self.r
        options = [d for d in room["devices"] if d["place"] or d["kind"] != "灯" or d["name"].endswith("灯带")]
        if not options:
            return None
        d = r.choice(options)
        if d["kind"] != "灯":
            return r.choice(KINDS[d["kind"]][lang]), self.kind_in(room, d["kind"])
        if d["place"] is None:
            strips = [x for x in self.kind_in(room, "灯") if x["lamp"] and x["lamp"][0] == "灯带"]
            if len(strips) > 1:
                return None
            return [r.choice(["灯带", "灯带的灯"]), "light strip", "lampu jalur"][lang], strips
        lamps = [x for x in self.kind_in(room, "灯") if x["place"] is d["place"]]
        lamp = d["lamp"][lang] if r.random() < .4 and d["lamp"][0] in d["name"] else LAMPS[0][lang]
        place = d["place"][lang]
        others = {x["place"][0] for x in self.kind_in(room, "灯") if x["place"]}
        same = [w for a, words in SAME_PLACE.items() if a == d["place"][0] for w in words if not any(o in w or w in o for o in others)]
        if lang == 0 and same and r.random() < .35:
            return r.choice(same) + r.choice(["的", ""]) + "灯", lamps
        sides = [x for x in self.kind_in(room, "灯") if x["place"] and "电脑桌" in x["place"][0]]
        if lang == 0 and "电脑桌" in place and "书桌" not in others and r.random() < .25:
            return r.choice(["电脑桌的灯", "书桌的灯", "桌子的灯"]), sides
        if lang == 0:
            above = "上面" if "上面" in d["name"] and "上面" not in place else ""
            return place + r.choice([above, above, "那边", ""]) + r.choice(["的", "", "的"]) + lamp, lamps
        return (f"{place} {lamp}" if not place.startswith("above") else f"{lamp} {place}") if lang == 1 else f"{lamp} {place}", lamps


ON = (["开{x}", "打开{x}", "把{x}打开", "{x}开一下", "帮我开{x}", "{x}开起来", "麻烦开一下{x}", "{x}给我开", "开下{x}", "on{x}", "{x} on 一下"], ["turn on {the} {x}", "switch on {the} {x}", "{x} on", "can you turn on {the} {x}"], ["buka {x}", "hidupkan {x}", "tolong pasang {x}", "on {x}"])
OFF = (["关{x}", "关掉{x}", "把{x}关掉", "{x}关一下", "帮我关{x}", "{x}关了", "把{x}关了吧", "{x}不用开了", "关下{x}", "{x}给我关掉", "off掉{x}", "{x} off 掉"], ["turn off {the} {x}", "switch off {the} {x}", "{x} off", "please turn {the} {x} off"], ["tutup {x}", "matikan {x}", "tolong tutup {x}", "off {x}"])
LOOK = (["{x}开着吗", "{x}有没有关", "看看{x}开了没", "{x}现在怎样", "{x}是开着还是关着"], ["is {the} {x} on", "did I turn off {the} {x}"], ["{x} buka lagi tak", "{x} dah tutup ke"])
DIGITS = "零一二三四五六七八九"


def chinese(n: int) -> str:
    if n == 100:
        return "一百"
    tens, ones = divmod(n, 10)
    return DIGITS[n] if n < 10 else ("" if tens == 1 else DIGITS[tens]) + "十" + (DIGITS[ones] if ones else "")


def _number(r: random.Random, n: int, lang: int) -> str:
    return chinese(n) if lang == 0 and r.random() < .55 else str(n)


def _say(r: random.Random, pattern: str, x: str) -> str:
    the = "" if x.startswith(("my ", "all ", "every")) or "'s" in x.split(" ")[0] or r.random() < .1 else "the"
    return " ".join(pattern.replace("{the}", the).replace("{x}", x).split()) if "{the}" in pattern else pattern.replace("{x}", x)


def _join(place: str, x: str, lang: int, r: random.Random) -> str:
    if not place:
        return x
    if lang == 0:
        return place + r.choice(["的", "", ""]) + x
    if lang == 2:
        return f"{x} {place}"
    return f"{place} {x}" if place.startswith("my ") or "'s" in place or r.random() < .5 else f"{x} in the {place}"


def _entry(do: str, devices: list[dict[str, Any]], what: str = "", value: Any = None) -> dict[str, Any]:
    ids = sorted({d["id"] for d in devices}, key=lambda i: int(i[1:]))
    return {"do": do, "ids": ids, **({"what": what} if what else {}), **({"value": value} if value is not None else {})}


def _setting(home: Home, x: str, devices: list[dict[str, Any]], lang: int) -> tuple[str, dict[str, Any]] | None:
    r, kind = home.r, devices[0]["kind"]
    if kind == "冷气":
        pick = r.randrange(11)
        if pick <= 2:
            n = r.randint(17, 29) if r.random() < .93 else r.choice([10, 35, 40, 45])
            said = _number(r, n, lang)
            text = r.choice([[f"{x}开{said}度", f"{x}调到{said}度", f"把{x}设{said}度", f"{x}{said}度"], [f"set the {x} to {said} degrees", f"{x} {said} degrees"], [f"set {x} {said} darjah", f"{x} tukar ke {said} darjah"]][lang])
            return text, _entry("set", devices, "temperature", n)
        if pick <= 4:
            up, n = r.random() < .5, r.choice([None, None, 1, 2, 3])
            by = [f"{chinese(n) if n != 2 else '两'}度", f" by {n} degrees", f" {n} darjah"][lang] if n else ["一点", " a bit", " sikit"][lang]
            word = [["调高", "升高"] if up else ["调低", "降低", "降"], ["turn up"] if up else ["turn down", "lower"], ["naikkan"] if up else ["turunkan"]][lang]
            text = [f"{x}{r.choice(word)}{by}", f"{r.choice(word)} the {x}{by}", f"{r.choice(word)} {x}{by}"][lang]
            if lang == 0 and not n and r.random() < .5:
                text = f"{x}{'暖' if up else '冷'}一点"
            return text, _entry("up" if up else "down", devices, "temperature", n)
        if pick <= 6:
            top, low = home.wind, 1
            n = r.randint(1, top)
            choices = [([f"{x}风速调到最大", f"{x}风开到最大", f"把{x}的风速开到最强"], ["{x} fan speed to max", "set the {x} to the highest fan speed"], ["kelajuan kipas {x} paling kuat"], "set", top), ([f"{x}风速最小", f"{x}风调到最小"], ["{x} fan speed to the lowest"], ["kelajuan kipas {x} paling rendah"], "set", low), ([f"{x}风速中", f"{x}风速调到中等"], [f"{{x}} fan speed medium"], ["kelajuan kipas {x} sederhana"], "set", (top + 1) // 2 if top % 2 else n) if top % 2 else ([f"{x}风速{n}"], [f"{{x}} fan speed {n}"], [f"kelajuan kipas {{x}} {n}"], "set", n), ([f"{x}风速{_number(r, n, 0)}档", f"{x}风速{_number(r, n, 0)}号", f"{x}风速调到{_number(r, n, 0)}号", f"{x}风速调到{_number(r, n, 0)}"], [f"{{x}} fan speed {n}"], [f"kelajuan kipas {{x}} {n}"], "set", n), ([f"{x}风大一点", f"{x}风速调大"], ["make the {x} blow stronger"], ["kuatkan angin {x}"], "up", None), ([f"{x}风小一点", f"{x}风太大了，调小"], ["make the {x} blow softer"], ["perlahankan angin {x}"], "down", None)]
            c = r.choice(choices)
            return r.choice(c[lang]).replace("{x}", x), _entry(c[3], devices, "wind", c[4])
        if pick <= 8:
            mode, words = r.choice([("cool", (["制冷", "冷气模式"], ["cool"], ["sejuk"])), ("dry", (["除湿", "抽湿"], ["dry"], ["dry"])), ("fan_only", (["送风", "只吹风"], ["fan only"], ["kipas sahaja"])), ("auto", (["自动"], ["auto"], ["auto"]))])
            word = r.choice(words[lang])
            return r.choice([[f"{x}开{word}", f"{x}调到{word}", f"把{x}换成{word}"], [f"set the {x} to {word} mode", f"{x} {word} mode"], [f"tukar {x} ke mod {word}"]][lang]), _entry("set", devices, "mode", mode)
        on = r.random() < .5
        text = r.choice([[f"{x}开摆风", f"让{x}的风上下摆", f"{x}扇叶摆动"] if on else [f"{x}不要摆风", f"{x}扇叶固定", f"{x}的风不要扫来扫去"], [f"turn on the {x} swing"] if on else [f"stop the {x} swing"], [f"buka swing {x}"] if on else [f"tutup swing {x}"]][lang])
        return text, _entry("set", devices, "swing", "on" if on else "off")
    if kind == "灯":
        pick = r.randrange(8)
        if pick <= 1:
            n = r.choice([5, 10, 20, 30, 40, 50, 60, 70, 80, 100])
            said = _number(r, n, lang)
            text = r.choice([[f"{x}调到百分之{said}", f"{x}亮度{said}", f"把{x}调到{n}%"], [f"set the {x} to {n}%", f"dim the {x} to {n} percent"], [f"set {x} {n}%", f"kecerahan {x} {n} peratus"]][lang])
            return text, _entry("set", devices, "brightness", n)
        if pick == 2:
            n, words = r.choice([(100, (["最亮"], ["full brightness"], ["paling terang"])), (1, (["最暗"], ["the dimmest"], ["paling malap"])), (50, (["一半亮"], ["half brightness"], ["separuh terang"]))])
            return [f"{x}调到{words[0][0]}", f"set the {x} to {words[1][0]}", f"set {x} {words[2][0]}"][lang], _entry("set", devices, "brightness", n)
        up = r.random() < .5
        if pick == 7:
            n = r.choice([2700, 3000, 3500, 4000, 4500, 5000, 6000, 6500])
            return [f"{x}色温{r.choice(['', '调到'])}{n}{r.choice(['', 'K'])}", f"set the {x} to {n}K", f"suhu warna {x} {n}K"][lang], _entry("set", devices, "color_temp", n)
        if pick == 6:
            return [f"{x}{'白' if up else '黄'}一点", f"make the {x} {'cooler white' if up else 'warmer yellow'}", f"{x} {'putih' if up else 'kuning'} sikit"][lang], _entry("up" if up else "down", devices, "color_temp")
        text = r.choice([[f"{x}亮一点", f"{x}调亮", f"{x}太暗了，亮一点"] if up else [f"{x}暗一点", f"{x}调暗", f"{x}太刺眼了，调暗"], [f"make the {x} brighter"] if up else [f"dim the {x}", f"make the {x} dimmer"], [f"terangkan sikit {x}"] if up else [f"malapkan {x}"]][lang])
        return text, _entry("up" if up else "down", devices, "brightness")
    if kind == "风扇":
        if r.random() < .5:
            n = r.randint(1, home.fan)
            return r.choice([[f"{x}开{_number(r, n, 0)}档", f"{x}调到{_number(r, n, 0)}"], [f"{x} speed {n}", f"set the {x} to {n}"], [f"{x} nombor {n}"]][lang]), _entry("set", devices, "wind", n)
        n, words = r.choice([(home.fan, ("最大", "max", "paling laju")), (1, ("最小", "the lowest", "paling perlahan"))])
        if r.random() < .5:
            return [f"{x}开到{words[0]}", f"set the {x} to {words[1]}", f"{x} {words[2]}"][lang], _entry("set", devices, "wind", n)
        up = r.random() < .5
        return [f"{x}{'大' if up else '小'}一点", f"{x} {'faster' if up else 'slower'}", f"{'lajukan' if up else 'perlahankan'} {x}"][lang], _entry("up" if up else "down", devices, "wind")
    if kind == "窗帘":
        n = r.choice([20, 30, 50, 70])
        half = n == 50 and r.random() < .6
        return ["%s开%s" % (x, "一半" if half else f"到百分之{_number(r, n, 0)}"), f"open the {x} {'halfway' if half else f'to {n}%'}", f"buka {x} {'separuh' if half else f'{n}%'}"][lang], _entry("set", devices, "position", n)
    return None


def _switch(r: random.Random, x: str, devices: list[dict[str, Any]], lang: int, do: str | None = None) -> tuple[str, dict[str, Any]]:
    do = do or r.choices(["on", "off", "look"], [4, 5, 1])[0]
    if devices[0]["kind"] == "窗帘" and lang == 0 and do != "look" and r.random() < .6:
        return r.choice(["拉开{x}", "{x}拉开"] if do == "on" else ["拉上{x}", "{x}拉上", "把{x}关上"]).replace("{x}", x), _entry(do, devices)
    return _say(r, r.choice({"on": ON, "off": OFF, "look": LOOK}[do][lang]), x), _entry(do, devices)


def _clause(home: Home, room: dict[str, Any], lang: int, plain: bool, here: bool = False) -> tuple[str, dict[str, Any]] | None:
    r = home.r
    found = home.one(room, lang) if r.random() < .6 else None
    if found is None:
        kind = r.choice(sorted({d["kind"] for d in room["devices"]}))
        found = r.choice(KINDS[kind][lang]), home.kind_in(room, kind)
    x, devices = found
    # The room is said unless it is one's own; a word for it may not exist in this language.
    place = "" if here else home.where(room, lang)
    if room is not home.own and not place and not here:
        return None
    x = _join(place, x, lang, r)
    if not plain and r.random() < .45 and (made := _setting(home, x, devices, lang)):
        return made
    return _switch(r, x, devices, lang)


def order(home: Home, lang: int) -> tuple[str, list[dict[str, Any]], str] | None:
    """A sentence, its answer and what is hard about it."""
    r, own = home.r, home.own
    room = own if own and own["devices"] and r.random() < .6 else r.choice([x for x in home.rooms if x["devices"]])
    hard = r.choices(["one", "both", "except", "two", "everything", "floor", "home", "absent", "elsewhere", "rooms", "keep", "again", "chain"], [28, 14, 9, 11, 5, 4, 4, 8, 8, 7, 4, 7, 9])[0]
    link = r.choice([["和", "跟", "还有", "、"], [" and "], [" dan ", " dengan "]][lang])
    if hard == "one":
        made = _clause(home, room, lang, False)
        return (made[0], [made[1]], hard) if made else None
    if hard == "again":  # the butler's last sentence says which device is meant, as in the intent question
        found = home.one(room, lang)
        place = home.where(room, lang)
        if not found or (room is not own and not place):
            return None
        x, devices = _join(place, found[0], lang, r), found[1]
        before = r.choice([[f"好的，{x}打开了。", f"{x}已经关了。", f"{x}开着。", f"{x}调好了。"], [f"Done, the {x} is on.", f"The {x} is off now."], [f"Ok, {x} dah buka.", f"{x} dah tutup."]][lang])
        made = _setting(home, "", devices, lang) if lang == 0 and r.random() < .6 else None
        if made and made[0][:1] in "把让的开调风扇亮暗暖冷白黄升降太大小不":
            text, entry = r.choice(["", "", "再"]) + made[0] if made[0][:1] in "亮暗暖冷白黄调大小" else made[0].replace("把", "把它").replace("让", "让它"), made[1]
        else:
            do = r.choice(["on", "off"])
            text, entry = r.choice([[["打开吧", "开回来", "还是开吧", "再打开"], ["关掉吧", "关了它", "还是关掉", "关回去"]], [["turn it back on"], ["turn it off again", "off it"]], [["buka balik"], ["tutup balik"]]][lang][do == "off"]), _entry(do, devices)
        return f"管家上一句：{before}\n对方现在说：{text}", [entry], hard
    if hard == "chain":  # several things about one device: 温度24度，风速1号，扇叶不要动
        coolers, found = home.kind_in(room, "冷气"), None
        place = home.where(room, lang)
        if room is not own and not place:
            return None
        if coolers and r.random() < .75:
            found = r.choice(KINDS["冷气"][lang]), coolers
        elif not (found := home.one(room, lang)) or found[1][0]["kind"] != "灯":
            return None
        x, devices = _join(place, found[0], lang, r), found[1]
        parts, entries = [], []
        if r.random() < .3 or found[1] is not coolers:
            text, entry = _switch(r, x, devices, lang, "on")
            parts.append(text)
            entries.append(entry)
        for _ in range(8):
            if len(parts) >= r.randint(2, 4):
                break
            named = not parts and (room is not own or bool(place) or r.random() < .8)
            made = _setting(home, x if named else "", devices, lang)
            if not made or made[1].get("what") in {e.get("what") for e in entries} or lang == 0 and not named and made[0][:1] in "把让的开调升降暖冷" or lang and not named and not made[0].strip():
                continue
            if lang == 0 and not named and made[1]["what"] == "temperature":
                made = r.choice(["温度", "温度", ""]) + made[0].replace("度", "度", 1), made[1]
            parts.append(" ".join(made[0].replace(" the  ", " it ").split()) if lang else made[0])
            entries.append(made[1])
        if len(parts) < 2:
            return None
        return r.choice([["，", " ", "，然后", ","], [", ", " and "], [", ", " dan "]][lang]).join(parts), entries, hard
    if hard in ("both", "except", "keep"):
        place, first, second = home.where(room, lang), home.one(room, lang), home.one(room, lang)
        if not first or not second or (room is not own and not place):
            return None
        a, b = {d["id"] for d in first[1]}, {d["id"] for d in second[1]}
        if hard == "both":
            if a & b:
                return None
            text, entry = _switch(r, _join(place, first[0] + link + second[0], lang, r), first[1] + second[1], lang, r.choice(["on", "off", "off"]))
            return text, [entry], hard
        lamps = home.kind_in(room, "灯")
        left = [d for d in lamps if d["id"] not in a]
        if first[1][0]["kind"] != "灯" or not left:
            return None
        if hard == "keep":
            text = [f"{place}只留{first[0]}，其他灯关掉", f"only keep the {_join(place, first[0], 1, r)}, turn off the other lights", f"tinggalkan {_join(place, first[0], 2, r)} saja, lampu lain tutup"][lang]
            return text, [_entry("off", left)], hard
        do = r.choice(["on", "off", "off"])
        inside = [place + r.choice(["的", ""]) if place else "", f" in the {place}" if place and not place.startswith("my") and "'s" not in place else f" in {place}" if place else "", f" {place}" if place else ""][lang]
        verb = [("打开", "关掉"), ("turn on", "turn off"), ("buka", "tutup")][lang][do == "off"]
        text = r.choice([[f"{inside}除了{first[0]}，其他的灯都{verb}", f"把{inside}灯都{verb}，{first[0]}不要{'开' if do == 'on' else '关'}", f"除了{inside}{first[0]}，{verb}全部灯"], [f"{verb} all the lights{inside} except the {first[0]}", f"{verb} everything but the {first[0]}{inside}, just the lights"], [f"{verb} semua lampu{inside} kecuali {first[0]}"]][lang])
        return text, [_entry(do, left)], hard
    if hard == "two":
        other = room if r.random() < .6 else r.choice(home.rooms)
        if room is not own and other is own:  # 开客厅灯，关冷气: whose aircon would be a guess
            return None
        first, second = _clause(home, room, lang, False), _clause(home, other, lang, False, here=other is room)
        if not first or not second or set(first[1]["ids"]) & set(second[1]["ids"]):
            return None
        return first[0] + r.choice([["，", "，然后", "，再", " "], [", ", " and ", " then "], [", ", " lepas tu ", " dan "]][lang]) + second[0], [first[1], second[1]], hard
    if hard == "everything":
        devices = room["devices"]
        place = home.where(room, lang) or (["我房间", "my room", "bilik saya"][lang] if room is own else "")
        if not place:
            return None
        do = r.choice(["off", "off", "on"])
        text = r.choice([[f"把{place}全部东西都{'关' if do == 'off' else '开'}了", f"{place}所有电器{'关掉' if do == 'off' else '打开'}"], [f"turn {do} everything in {'' if place.startswith('my') or chr(39) in place else 'the '}{place}"], [f"{'tutup' if do == 'off' else 'buka'} semua benda dalam {place}"]][lang])
        return text, [_entry(do, devices)], hard
    if hard in ("floor", "home"):
        kind = r.choice(["灯", "灯", "冷气", "风扇", "窗帘"])
        floor = r.choice(sorted({x["floor"] for x in home.rooms}))
        devices = [d for x in home.rooms if hard == "home" or x["floor"] == floor for d in x["devices"] if d["kind"] == kind]
        if not devices or len(devices) > 60:
            return None
        names = {"底楼": ("downstairs", "tingkat bawah"), "一楼": ("first floor", "tingkat satu"), "二楼": ("second floor", "tingkat dua")}
        place = r.choice([["全家", "全屋", "家里所有", "整间屋子"], ["whole house"], ["seluruh rumah"]][lang]) if hard == "home" else (floor if lang == 0 else names[floor][lang - 1])
        word = KINDS[kind][lang][0]
        x = [place + r.choice(["的", ""]) + word, f"{word} {'in the' if hard == 'home' else 'on the' if place != 'downstairs' else ''} {place}".replace("  ", " "), f"semua {word} {place}"][lang]
        text, entry = _switch(r, x, devices, lang, r.choice(["on", "off", "off"]))
        return text, [entry], hard
    if hard in ("absent", "elsewhere"):
        kind = r.choice([k for k in KINDS if k != "灯"])
        here = {d["kind"] for d in own["devices"]} if own else set()
        homes = [x for x in home.rooms if home.kind_in(x, kind)]
        if kind in here:
            return None
        text, entry = _switch(r, r.choice(KINDS[kind][lang]), homes[0]["devices"] if homes else [{"kind": kind, "id": "x0"}], lang)
        if hard == "absent":
            return (text, [], hard) if not homes else None
        if not homes:
            return None
        devices = home.kind_in(None, kind)
        return text, [_entry(entry["do"] if len(homes) == 1 else "ask", devices)], hard
    others = [x for x in home.rooms if x is not room]
    if not others:
        return None
    other, kind = r.choice(others), r.choice(["灯", "冷气", "风扇", "窗帘"])
    places = [home.where(x, lang) or (["我房间", "my room", "bilik saya"][lang] if x is own else "") for x in (room, other)]
    if not all(places) or not home.kind_in(room, kind) or not home.kind_in(other, kind):
        return None
    text, entry = _switch(r, _join(link.join(places), KINDS[kind][lang][0], lang, r), home.kind_in(room, kind) + home.kind_in(other, kind), lang, r.choice(["on", "off", "off"]))
    return text, [entry], hard


def samples(count: int, seed: int, misheard: Any = None) -> list[dict[str, Any]]:
    r, rows, seen = random.Random(seed), [], set()
    while len(rows) < count:
        home = Home(r, r.choices(["s", "m", "l"], [35, 43, 22])[0])
        lang = r.choices([0, 1, 2], [70, 15, 15])[0]
        if not home.devices or not (made := order(home, lang)):
            continue
        text, answer, hard = made
        if misheard and lang == 0 and r.random() < .12:
            text = misheard(text, r)
        if lang == 0 and hard != "again" and r.random() < .06:
            text = r.choice(["不是，我要你", "我是说", "我让你", "管家，", "喂，", "等下，"]) + text
        text = text.strip() + (r.choice(["。", "，", "！"] if lang == 0 else [".", "!"]) if r.random() < .12 else "")
        if text in seen and r.random() < .7:
            continue
        seen.add(text)
        rows.append({"task": "device", "hard": hard, "lang": ("zh", "en", "ms")[lang], "devices": len(home.devices), "messages": [{"role": "system", "content": home.system()}, {"role": "user", "content": text}, {"role": "assistant", "content": compact(answer)}]})
    return rows


if __name__ == "__main__":
    for row in samples(40, 5):
        print(row["hard"], row["devices"], "|", row["messages"][1]["content"], "→", row["messages"][2]["content"][:150])
