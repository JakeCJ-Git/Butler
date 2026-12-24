"""Spoken times in Chinese, English and Malay with the values they stand for, built from the answer."""

from __future__ import annotations

import random
from typing import Any

try:
    from .formats import TIME_KEYS, TIME_SYSTEM, compact
    from .make_devices import chinese
except ImportError:
    from formats import TIME_KEYS, TIME_SYSTEM, compact
    from make_devices import chinese

ZH_DAY = "一二三四五六"
EN_DAY = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MS_DAY = ["Isnin", "Selasa", "Rabu", "Khamis", "Jumaat", "Sabtu", "Ahad"]
EN_MONTH = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
MS_MONTH = ["Januari", "Februari", "Mac", "April", "Mei", "Jun", "Julai", "Ogos", "September", "Oktober", "November", "Disember"]
EN_NUM = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]
MS_NUM = ["kosong", "satu", "dua", "tiga", "empat", "lima", "enam", "tujuh", "lapan", "sembilan", "sepuluh"]
# what for, and the hour of the day it is done at when only a bare hour is said
MORNING = [("起床", "wake me up", "kejutkan saya"), ("上班", "leave for work", "pergi kerja"), ("送孩子上学", "send the kids to school", "hantar anak ke sekolah"), ("吃早餐", "have breakfast", "sarapan"), ("晨跑", "go for a morning run", "jogging pagi")]
EVENING = [("吃晚饭", "have dinner", "makan malam"), ("看球赛", "watch the match", "tengok bola"), ("倒垃圾", "take out the trash", "buang sampah"), ("去夜市", "go to the night market", "pergi pasar malam"), ("洗碗", "wash the dishes", "basuh pinggan")]
ANY = [("开会", "have a meeting", "mesyuarat"), ("看医生", "see the doctor", "jumpa doktor"), ("打羽毛球", "play badminton", "main badminton"), ("收包裹", "collect a parcel", "ambil bungkusan"), ("打电话给客户", "call the client", "telefon pelanggan"), ("洗车", "wash the car", "basuh kereta"), ("交水电费", "pay the bills", "bayar bil"), ("上课", "go to class", "pergi kelas"), ("剪头发", "get a haircut", "gunting rambut"), ("关火", "turn off the stove", "tutup api dapur"), ("喂猫", "feed the cat", "beri makan kucing"), ("拜神", "pray", "sembahyang"), ("买菜", "buy groceries", "beli barang dapur"), ("修冷气", "get the aircon serviced", "servis aircond"), ("搬家", "move house", "pindah rumah")]
OLD = [(3, 5, 5), (7, 14, 2), (11, 9, 1), (1, 20, 3), (9, 27, 7), (5, 3, 6)]


def hm(minutes: int) -> str:
    return f"{'-' if minutes < 0 else ''}{abs(minutes) // 60}:{abs(minutes) % 60:02d}"


def number(r: random.Random, n: int, lang: int) -> str:
    if lang == 0:
        return str(n) if r.random() < .45 else "两" if n == 2 else chinese(n)
    return str(n) if n > 10 or r.random() < .6 else (EN_NUM, MS_NUM)[lang - 1][n]


def length(r: random.Random, lang: int, days: bool = False) -> tuple[str, int]:
    if days and r.random() < .5:
        n = r.choice([1, 1, 2, 2, 3, 7])
        if n == 7:
            return ["一个星期", "a week", "seminggu"][lang], 7 * 1440
        return [f"{number(r, n, 0)}天", "a day" if n == 1 and r.random() < .5 else f"{number(r, n, 1)} day{'s' * (n > 1)}", "sehari" if n == 1 else f"{number(r, n, 2)} hari"][lang], n * 1440
    pick = r.random()
    if pick < .42:
        n = r.choice([3, 5, 10, 10, 12, 15, 15, 20, 20, 25, 30, 30, 35, 40, 45, 50])
        if n == 15 and lang == 0 and r.random() < .3:
            return "一刻钟", 15
        return [f"{number(r, n, 0)}分钟", f"{number(r, n, 1)} {r.choice(['minutes', 'mins'])}", f"{number(r, n, 2)} minit"][lang], n
    if pick < .56:
        return [r.choice(["半小时", "半个小时", "半个钟", "半个钟头"]), r.choice(["half an hour", "half hour"]), "setengah jam"][lang], 30
    if pick < .84:
        n = r.choice([1, 1, 1, 2, 2, 3, 4, 5, 6])
        return [f"{number(r, n, 0)}{r.choice(['个小时', '小时', '个钟', '个钟头'])}", r.choice(["an hour", "one hour", "1 hour"]) if n == 1 else f"{number(r, n, 1)} hours", r.choice(["satu jam", "sejam", "1 jam"]) if n == 1 else f"{number(r, n, 2)} jam"][lang], n * 60
    n = r.choice([1, 1, 2, 3])
    return [f"{number(r, n, 0)}个半{r.choice(['小时', '钟'])}", r.choice(["an hour and a half", "one and a half hours"]) if n == 1 else f"{number(r, n, 1)} and a half hours", f"{number(r, n, 2)} jam setengah"][lang], n * 60 + 30


def clock(r: random.Random, lang: int, bare: str = "") -> tuple[str, str]:
    """A time of day. bare: morning, evening or any, when the words leave out which half of the day."""
    minute = r.choices([0, 30, 15, 45, 10, 20, 40, 50], [62, 20, 5, 4, 3, 2, 2, 2])[0]
    if not bare and r.random() < .05:
        return [("中午", "12:00"), ("noon", "12:00"), ("tengah hari", "12:00")][lang]
    if not bare and r.random() < .07:
        half = r.random() < .25
        return [(r.choice(["晚上", "半夜", "今晚"][:2]) + "十二点" + "半" * half), "12:30am" if half else r.choice(["midnight", "12 midnight"]), "12 tengah malam" if not half else "12.30 tengah malam"][lang], "24:30" if half else "24:00"
    hour = {"morning": r.randint(5, 11), "evening": r.randint(18, 22), "any": r.choice([1, 2, 3, 4, 5, 6]) + 12}.get(bare) or r.choice([5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23])
    h12 = hour if hour <= 12 else hour - 12
    if lang == 0:
        part = "" if bare else r.choice(["早上", "早上", "上午"] if hour >= 8 else ["早上", "清晨"]) if hour < 12 else r.choice(["中午", "下午"]) if hour in (12, 13) else "下午" if hour < 18 else r.choice(["傍晚", "晚上"]) if hour == 18 else "晚上"
        if not bare and hour > 12 and r.random() < .06:
            return f"{hour}:{minute:02d}", f"{hour}:{minute:02d}"
        said = str(h12) if r.random() < .45 else "两" if h12 == 2 else chinese(h12)
        tail = "" if not minute else "半" if minute == 30 else r.choice(["一刻", "十五分"]) if minute == 15 else f"{chinese(minute)}{r.choice(['分', ''])}"
        return f"{part}{said}点{tail}", f"{hour}:{minute:02d}"
    if lang == 1:
        end = "" if bare else r.choice(["am", " am"]) if hour < 12 else r.choice(["pm", " pm"])
        if minute == 30 and r.random() < .3:
            return f"half past {EN_NUM[h12] if h12 < 11 else h12}" + ("" if bare else " in the morning" if hour < 12 else " in the afternoon" if hour < 18 else " at night"), f"{hour}:30"
        return f"{h12}{f':{minute:02d}' if minute else ''}{end}", f"{hour}:{minute:02d}"
    part = "" if bare else " pagi" if hour < 12 else " tengah hari" if hour in (12, 13) else " petang" if hour < 19 else " malam"
    tail = "" if not minute else " setengah" if minute == 30 and r.random() < .6 else f".{minute:02d}"
    said = str(h12) if tail.startswith(".") or r.random() < .6 or h12 > 10 else MS_NUM[h12]
    return f"{r.choice(['pukul ', 'pukul ', 'jam '])}{said}{tail}{part}", f"{hour}:{minute:02d}"


def day(r: random.Random, lang: int) -> tuple[str, dict[str, Any]]:
    pick = r.random()
    if pick < .42:
        n = r.choices([0, 1, 2, 3], [2, 5, 4, 3])[0]
        return r.choice([[["今天"], ["明天", "明日"], ["后天"], ["大后天"]], [["today"], ["tomorrow"], ["the day after tomorrow", "day after tomorrow"], ["in three days"]], [["hari ini"], ["esok"], ["lusa"], ["tulat"]]][lang][n]), {"days": n}
    if pick < .52:
        n = r.choice([3, 4, 5, 6, 10, 7, 14, 21])
        if n % 7 == 0:
            weeks = n // 7
            return [f"{number(r, weeks, 0)}个星期后", "in a week" if weeks == 1 else f"in {number(r, weeks, 1)} weeks", f"{number(r, weeks, 2)} minggu lagi"][lang], {"days": n}
        return [f"{number(r, n, 0)}天后", f"in {number(r, n, 1)} days", f"{number(r, n, 2)} hari lagi"][lang], {"days": n}
    if pick < .82:
        d, which = r.randint(1, 7), r.choices(["", "this", "next"], [5, 1, 4])[0]
        zh = "天" if d == 7 and r.random() < .6 else "日" if d == 7 else ZH_DAY[d - 1]
        said = [{"": "", "this": "这个", "next": r.choice(["下个", "下"])}[which] + r.choice(["星期", "星期", "礼拜", "周"]) + ("日" if zh == "天" and False else zh), {"": r.choice(["", "on "]), "this": "this ", "next": "next "}[which] + EN_DAY[d - 1], r.choice(["hari ", ""]) + MS_DAY[d - 1] + {"": "", "this": " ini", "next": " depan"}[which]][lang]
        return said, {**({"week": which} if which else {}), "weekday": d}
    n = r.randint(1, 31)
    if pick < .88:
        return [f"{number(r, n, 0) if n != 2 else '2'}号", f"on the {n}{'th' if 10 < n < 20 or n % 10 not in (1, 2, 3) else ['st', 'nd', 'rd'][n % 10 - 1]}", f"{n} haribulan"][lang], {"date": n}
    m = r.randint(1, 12)
    n = min(n, 28 if m == 2 else 30)
    return [f"{number(r, m, 0) if m != 2 else '2'}月{number(r, n, 0) if n != 2 else '2'}{r.choice(['号', '号', '日'])}", r.choice([f"{EN_MONTH[m - 1]} {n}", f"{n} {EN_MONTH[m - 1]}"]), f"{n} {MS_MONTH[m - 1]}"][lang], {"month": m, "date": n}


def _task(r: random.Random, lang: int, hour: str) -> tuple[str, str]:
    """What for, and which half of the day a bare hour means."""
    if r.random() < .18:
        when, tasks = r.choice([("morning", MORNING), ("evening", EVENING), ("any", ANY), ("any", ANY)])
        return r.choice(tasks)[lang], when
    return r.choice(ANY + EVENING + MORNING)[lang], ""


def _new(r: random.Random, lang: int) -> tuple[str, dict[str, Any]]:
    pick = r.random()
    remind = [["提醒我", "叫我", "记得叫我"], ["remind me to ", "remind me to "], ["ingatkan saya ", "ingatkan saya "]][lang]
    task, bare = _task(r, lang, "")
    if pick < .17:
        text, n = length(r, lang)
        after = r.choice([[f"{text}后", f"{text}之后", f"过{text}", f"再过{text}"], [f"in {text}", f"{text} later", f"{text} from now"], [f"lagi {text}", f"lagi {text}", f"dalam {text}", f"{text} lagi"]][lang])
        said = r.choice([f"{after}{r.choice(remind)}{task}", f"{r.choice(remind)}{after}{task}"]) if lang == 0 else r.choice([f"{after} {r.choice(remind)}{task}", f"{r.choice(remind)}{task} {after}"])
        return said, {"after": hm(n)}
    if pick < .22:
        return (r.choice(remind) + task) if lang else r.choice(remind) + task, {}
    if pick < .33:
        every, repeat, extra = r.choice([(["每天", "every day", "setiap hari"], "daily", {}), None, None]) or (None, None, None)
        if every is None:
            if r.random() < .65:
                d = r.randint(1, 7)
                every, repeat, extra = [f"每{r.choice(['个星期', '星期', '周'])}{'日' if d == 7 else ZH_DAY[d - 1]}", f"every {EN_DAY[d - 1]}", f"setiap {r.choice(['hari ', ''])}{MS_DAY[d - 1]}"], "weekly", {"weekday": d}
            elif r.random() < .75:
                n = r.randint(1, 28)
                every, repeat, extra = [f"每个月{n}号", f"on day {n} of every month", f"setiap {n} haribulan"], "monthly", {"date": n}
            else:
                m, n = r.randint(1, 12), r.randint(1, 28)
                every, repeat, extra = [f"每年{m}月{n}号", f"every year on {EN_MONTH[m - 1]} {n}", f"setiap tahun {n} {MS_MONTH[m - 1]}"], "yearly", {"month": m, "date": n}
        c, start = clock(r, lang)
        return (f"{every[0]}{c}{r.choice(remind)}{task}" if lang == 0 else r.choice([f"{every[lang]} {c} {r.choice(remind)}{task}", f"{r.choice(remind)}{task} {every[lang]} {c}"])), {**extra, "start": start, "repeat": repeat}
    if pick < .47:  # looking at the calendar, no hour
        whole = r.choice(["week", "week", "weekend", "month", None, None])
        ask = [["有什么安排", "有什么行程", "有什么活动", "忙不忙", "有空吗", "有事吗"], ["what do I have", "am I free", "anything on"], ["ada apa", "ada apa apa acara tak", "saya free tak"]][lang]
        if whole is None:
            d, slots = day(r, lang)
        else:
            following = r.random() < .55
            d = {"week": [["这个星期", "这周"], ["下个星期", "下星期", "下周"]], "weekend": [["这个周末", "周末"], ["下个周末"]], "month": [["这个月"], ["下个月"]]}[whole][following] if lang == 0 else [{"week": "week", "weekend": "weekend", "month": "month"}[whole], {"week": "minggu", "weekend": "hujung minggu", "month": "bulan"}[whole]][lang - 1]
            d = r.choice(d) if lang == 0 else f"{'next' if following else 'this'} {d}" if lang == 1 else f"{d} {'depan' if following else 'ini'}"
            slots = {"months": int(following), "whole": "month"} if whole == "month" else {"week": "next" if following else "this", "whole": whole}
        return (d + r.choice(ask) if lang == 0 else f"{r.choice(ask)} {d}" if r.random() < .5 else f"{d} {r.choice(ask)}"), slots
    if pick < .53:  # some days, no hour
        a = r.randint(1, 26)
        b, m = r.randint(a + 1, 28), r.randint(1, 12)
        with_month = r.random() < .5
        away = [["出差", "去旅行", "请假", "回乡下"], ["business trip", "holiday", "leave"], ["cuti", "balik kampung"]][lang]
        said = [f"{f'{m}月' if with_month else ''}{a}号到{b}号{r.choice(away)}", f"{r.choice(away)} from {f'{EN_MONTH[m - 1]} ' if with_month else 'the '}{a} to {b}", f"{r.choice(away)} {a} sampai {b} {MS_MONTH[m - 1] if with_month else 'haribulan'}"][lang]
        return said, {**({"month": m} if with_month else {}), "date": a, "last_date": b}
    if pick < .57:
        d, slots = day(r, lang)
        return [f"{d}{r.choice(['全天', '一整天', ''])}{r.choice(['请假', '休息', '去玩'])}", f"{r.choice(['leave', 'day off', 'all day trip'])} {d}", f"cuti {d}"][lang], slots
    d, slots = day(r, lang) if r.random() < .8 else ("", {})
    if slots.get("days", 9) == 0 and r.random() < .4 and lang == 0:
        d = "今天"
    c, start = clock(r, lang, bare)
    slots = {**slots, "start": start}
    if start.startswith("24") and lang == 0 and not d and r.random() < .5:
        c, slots = c.replace("半夜", "晚上").replace("晚上", "今晚"), {"days": 0, "start": start}
    tail = ""
    follow = r.random()
    if follow < .2 and not start.startswith("24") and not bare:
        h, mi = map(int, start.split(":"))
        more = r.choice([60, 60, 90, 120, 120, 180])
        end = h * 60 + mi + more
        if end < 24 * 60:
            eh, em = divmod(end, 60)
            e12 = eh if eh <= 12 else eh - 12
            tail = [f"到{'两' if e12 == 2 else chinese(e12)}点{'半' if em == 30 else '' if not em else chinese(em) + '分'}", f" to {e12}{f':{em:02d}' if em else ''}{'am' if eh < 12 else 'pm'}", f" sampai {e12}{f'.{em:02d}' if em else ''}{' pagi' if eh < 12 else ' petang' if eh < 19 else ' malam'}"][lang]
            slots["end"] = f"{eh}:{em:02d}"
    elif follow < .3:
        text, n = length(r, lang)
        body = [f"{task}{text}", f"{task} for {text}", f"{task} selama {text}"][lang]
        return (f"{d}{c}{body}" if lang == 0 else f"{body} {d} {c}"), {**slots, "lasts": hm(n)}
    elif follow < .42:
        text, n = length(r, lang)
        slots["before"] = hm(n)
        return [f"{d}{c}{r.choice(['要', ''])}{task}，{r.choice(['提前', '提早'])}{text}{r.choice(['提醒我', '叫我'])}", f"{task} {d} {'at ' if c[:1].isdigit() else ''}{c}, remind me {text} {r.choice(['before', 'earlier'])}", f"{task} {d} {c}, ingatkan saya {text} {r.choice(['awal', 'sebelum'])}"][lang], slots
    if lang == 0:
        return r.choice([f"{d}{c}{tail}{r.choice(['提醒我', '叫我', '要', ''])}{task}", f"{d}{c}{tail}{task}", f"{r.choice(remind)}{d}{c}{tail}{task}"]), slots
    joined = " ".join(f"{d} {'at ' if lang == 1 and c[:1].isdigit() and r.random() < .5 else ''}{c}{tail}".split())
    return r.choice([f"{joined} {r.choice(remind)}{task}", f"{r.choice(remind)}{task} {joined}", f"{task} {joined}"]), slots


def _moved(r: random.Random, lang: int) -> tuple[str, dict[str, Any]]:
    m, d, w = r.choice(OLD)
    h = r.choice([8, 9, 10, 14, 15, 16, 19, 20])
    end = f" 到 {h + 1}:00" if r.random() < .6 else ""
    old = f"原来的时间：{m}月{d}日（周{'日' if w == 7 else ZH_DAY[w - 1]}）{h:02d}:00{end}\n对方说："
    pick, thing = r.random(), r.choice(["", "", "那个", "会议"]) if lang == 0 else ""
    if pick < .5:
        text, n = length(r, lang, days=True)
        later = r.random() < .55
        said = r.choice([[f"推迟{text}", f"推后{text}", f"往后推{text}", f"推{text}", f"延后{text}", f"晚{text}"] if later else [f"提前{text}", f"提早{text}", f"早{text}", f"往前挪{text}"], [f"push it back {text}", f"delay it by {text}", f"{text} later"] if later else [f"move it {text} earlier", f"{text} earlier"], [f"lewatkan {text}", f"tangguh {text}"] if later else [f"awalkan {text}", f"{text} lebih awal"]][lang])
        return old + thing + said, {"move": hm(n if later else -n)}
    to = r.choice([["改到", "换到", "改成", "挪到"], ["change it to ", "move it to ", "make it "], ["tukar ke ", "ubah ke "]][lang])
    if pick < .68:
        c, start = clock(r, lang)
        return old + thing + to + c, {"start": start}
    if pick < .82:
        t, slots = day(r, lang)
        return old + thing + to + t.removeprefix("on "), slots
    if pick < .92:
        (t, slots), (c, start) = day(r, lang), clock(r, lang)
        return old + thing + f"{to}{t.removeprefix('on ')}{'' if lang == 0 else ' '}{c}", {**slots, "start": start}
    text, n = length(r, lang)
    return old + [f"{thing}{r.choice(['改成', '延长到', '缩短到'])}{text}", f"make it {text} long", f"jadikan {text} sahaja"][lang], {"lasts": hm(n)}


def samples(count: int, seed: int) -> list[dict[str, Any]]:
    r, rows, seen = random.Random(seed), [], set()
    while len(rows) < count:
        lang = r.choices([0, 1, 2], [60, 20, 20])[0]
        moved = r.random() < .25
        text, slots = (_moved if moved else _new)(r, lang)
        text = text if moved else " ".join(text.split())
        if text in seen:
            continue
        seen.add(text)
        rows.append({"task": "time", "hard": "moved" if moved else "new", "lang": ("zh", "en", "ms")[lang], "messages": [{"role": "system", "content": TIME_SYSTEM}, {"role": "user", "content": text}, {"role": "assistant", "content": compact({k: slots[k] for k in TIME_KEYS if k in slots})}]})
    return rows


if __name__ == "__main__":
    for row in samples(70, 4):
        print(row["messages"][1]["content"].replace("\n", " ⏎ "), "→", row["messages"][2]["content"])
