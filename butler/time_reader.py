"""What time somebody means: the model fills in a small form, and code only looks up the calendar.

No words are matched here, so one hour later, satu jam lagi and 一个钟后 are the same to the code. The model is never
asked to count: it picks 下个星期二 or copies 7月2号 and 7:30, and a length has a box for each unit, like the hours,
minutes and seconds of Home Assistant's timers (https://developers.home-assistant.io/docs/intent_builtin).
Told what time it is now, it starts adding by itself and gets it wrong, so it is not told.

Asked for 1:30 it wrote 0:10 for an hour; asked for the 24 hour clock it wrote 21:30 for half past ten; with boxes a
reminder does not have, it filled those. Hence one form for each kind of question, in words people use.
"""

from __future__ import annotations

import calendar
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

_WEEKDAYS = "一二三四五六日"
_NEAR = {"前天": -2, "昨天": -1, "今天": 0, "明天": 1, "后天": 2, "大后天": 3}
_WHICH = {"上个": -1, "这个": 0, "下个": 1}
_REPEAT = {
    "每天": ("daily", 1), "每两天": ("daily", 2), "每三天": ("daily", 3),
    "每星期": ("weekly", 1), "每两星期": ("weekly", 2),
    "每月": ("monthly", 1), "每两个月": ("monthly", 2), "每三个月": ("monthly", 3), "每半年": ("monthly", 6),
    "每年": ("yearly", 1),
}
_STEP = {"daily": {"天": 1}, "weekly": {"星期": 1}, "monthly": {"月": 1}, "yearly": {"月": 12}}
_PARTS: dict[str, tuple[int, int]] = {"凌晨": (0, 6), "早上": (6, 12), "中午": (11, 14), "下午": (12, 19), "晚上": (18, 24)}

_NUMBERED = r"(?:(20[0-9][0-9]年|今年|明年|后年)?([1-9]|1[0-2])月|(下个月))?([1-9]|[12][0-9]|3[01])号"
_LABELS = [*_NEAR, *(f"{which}{span}" for which in _WHICH for span in ("星期", "周末", "月")),
           *(f"{which}星期{d}" for which in ("", "上个", "下个") for d in _WEEKDAYS)]
_DAY = {"type": "string", "pattern": f"^({'|'.join(_LABELS)}|{_NUMBERED.replace('?:', '')})$"}
_CLOCK = {"type": "string", "pattern": "^((凌晨|早上|中午|下午|晚上)?([1-9]|1[0-2])|([01]?[0-9]|2[0-3])):[0-5][0-9]$"}
_LENGTH = {
    "type": "object",
    "properties": {"月": {"type": "integer"}, "星期": {"type": "integer"}, "天": {"type": "integer"},
                   "小时": {"type": "number"}, "分钟": {"type": "number"}},
    "additionalProperties": False,
}
_BOXES: dict[str, tuple[dict[str, Any], str]] = {
    "推迟": (_LENGTH, "比原来晚多久"),
    "提前": (_LENGTH, "比原来早多久"),
    "过多久以后": (_LENGTH, "从现在起再过几个月、几星期、几天、几小时、几分钟"),
    "哪天": (_DAY, "只填日子（如 明天、星期二、7月2号、lusa）；几点（如 8点、pukul 8）不填这里"),
    "从哪天": (_DAY, "从哪天开始"),
    "到哪天": (_DAY, "说的是好几天，最后一天"),
    "几点": (_CLOCK, "照说的填，像 晚上7:30；没说早上还是晚上，就只写 7:30"),
    "到几点": (_CLOCK, "几点结束，写法一样"),
    "做多久": (_LENGTH, "对方说了要多少时间"),
    "提早多久提醒": (_LENGTH, "对方说了要提早才填"),
    # Without 接下来 there was no box for 等下, and tomorrow was filled in.
    "时段": ({"enum": [*_PARTS, "接下来"]}, "一天里的哪一段：早上（上午、pagi）、中午（tengah hari）、下午（傍晚、petang）、晚上（malam）、凌晨；从现在起的几个小时就是接下来；问整天或没说就不填"),
    "重复": ({"enum": list(_REPEAT)}, "对方说了每天、每星期、every day、setiap hari 这种才填"),
    "每逢": ({"type": "array", "items": {"enum": [f"星期{d}" for d in _WEEKDAYS]}}, "每个星期都做的是星期几，几天就写几个；工作日是星期一到星期五，周末是星期六和星期日"),
    "做几次": ({"type": "integer"}, "对方说了只做几次、连续几天或几晚（如连着几天、for N days）才填"),
    "做到哪天": (_DAY, "对方说了到哪天为止（如 until、sampai）才填，写最后一天；没说到哪天不要填"),
}
_TASK = "把对方说的时间填进表格。中文、英文、马来文都一样，照意思填。只填对方说到的，没说到的不填，也不用算。"
_MOVING = "这件事已经定了时间，对方要改。"

_MOVES: list[tuple[str, dict[str, Any]]] = [
    ("推迟四十分钟", {"推迟": {"分钟": 40}}),
    ("改到六点", {"几点": "6:00"}),
    ("提前一天", {"提前": {"天": 1}}),
    ("改到星期二", {"哪天": "星期二"}),
    ("change it to next Monday 9am", {"哪天": "下个星期一", "几点": "早上9:00"}),
    ("lewatkan sejam", {"推迟": {"小时": 1}}),
]
FORMS: dict[str, tuple[str, list[tuple[str, dict[str, Any]]]]] = {
    "reminder": ("过多久以后 哪天 几点 提早多久提醒 重复", [
        ("20分钟后叫我", {"过多久以后": {"分钟": 20}}),
        ("sejam lagi ingatkan saya masak", {"过多久以后": {"小时": 1}}),
        ("两个星期后早上九点提醒我", {"过多久以后": {"星期": 2}, "几点": "早上9:00"}),
        ("每天早上七点叫我", {"几点": "早上7:00", "重复": "每天"}),
        ("星期天早上六点叫我", {"哪天": "星期日", "几点": "早上6:00"}),
        ("every night 9pm", {"几点": "晚上9:00", "重复": "每天"}),
        ("五点半提醒我煮饭", {"几点": "5:30"}),
        ("next Tuesday 10am remind me", {"哪天": "下个星期二", "几点": "早上10:00"}),
        ("lusa pukul 4 petang", {"哪天": "后天", "几点": "下午4:00"}),
        ("pukul 7 malam ingatkan saya masak", {"几点": "晚上7:00"}),
        ("ingatkan dia minum air pukul 3 petang", {"几点": "下午3:00"}),
        ("每个月12号早上八点", {"哪天": "12号", "几点": "早上8:00", "重复": "每月"}),
        ("setiap Khamis pukul 6 petang", {"哪天": "星期四", "几点": "下午6:00", "重复": "每星期"}),
        ("7月2号下午一点提醒我", {"哪天": "7月2号", "几点": "下午1:00"}),
        ("晚上八点上课，提早二十分钟叫我", {"几点": "晚上8:00", "提早多久提醒": {"分钟": 20}}),
        ("每个月28号提醒我", {"哪天": "28号", "重复": "每月"}),
        ("提醒我浇花", {}),
    ]),
    "calendar": ("过多久以后 哪天 到哪天 几点 到几点 做多久", [
        ("明天下午两点到三点半开会", {"哪天": "明天", "几点": "下午2:00", "到几点": "下午3:30"}),
        ("next Tuesday 10am dentist", {"哪天": "下个星期二", "几点": "早上10:00"}),
        ("星期天晚上七点打球两个小时", {"哪天": "星期日", "几点": "晚上7:00", "做多久": {"小时": 2}}),
        ("lusa pukul 4 petang", {"哪天": "后天", "几点": "下午4:00"}),
        ("四天后早上九点开会", {"过多久以后": {"天": 4}, "几点": "早上9:00"}),
        ("7月2号到4号出国", {"哪天": "7月2号", "到哪天": "4号"}),
        ("星期六全天", {"哪天": "星期六"}),
        ("记一下要剪头发", {}),
    ]),
    # Until when somebody may use something: in the calendar's form 今天晚上十点前 kept the day and lost the hour, and
    # without a box for the start, 从今天起 was filled in as the end.
    "lend": ("从哪天 到哪天 到几点 做多久", [
        ("借他用到晚上七点", {"到几点": "晚上7:00"}),
        ("她今天下午五点前都可以用", {"到哪天": "今天", "到几点": "下午5:00"}),
        ("给他用四个小时", {"做多久": {"小时": 4}}),
        ("until Friday", {"到哪天": "星期五"}),
        ("before noon tomorrow", {"到哪天": "明天", "到几点": "中午12:00"}),
        ("sampai pukul 6 petang", {"到几点": "下午6:00"}),
        ("pinjam seminggu", {"做多久": {"星期": 1}}),
        ("she can always use it from now on", {"从哪天": "今天"}),
        ("让他开我的灯", {}),
    ]),
    "look": ("哪天 到哪天", [
        ("minggu depan ada apa", {"哪天": "下个星期"}),
        ("anything on next month", {"哪天": "下个月"}),
        ("what's on this Saturday", {"哪天": "星期六"}),
        ("lusa ada apa", {"哪天": "后天"}),
        ("7月2号到4号有什么事", {"哪天": "7月2号", "到哪天": "4号"}),
        ("有什么安排", {}),
    ]),
    "weather": ("哪天 到哪天 时段", [
        ("明天天气怎样", {"哪天": "明天"}),
        ("esok panas tak", {"哪天": "明天"}),
        ("esok pagi sejuk tak", {"哪天": "明天", "时段": "早上"}),
        ("this evening cold or not", {"哪天": "今天", "时段": "晚上"}),
        ("后天下午出门", {"哪天": "后天", "时段": "下午"}),
        ("malam ni sejuk ke", {"哪天": "今天", "时段": "晚上"}),
        ("星期五到星期日", {"哪天": "星期五", "到哪天": "星期日"}),
        ("Wednesday morning", {"哪天": "星期三", "时段": "早上"}),
        ("petang esok", {"哪天": "明天", "时段": "下午"}),
        ("cold later or not", {"时段": "接下来"}),
        ("这周末冷不冷", {"哪天": "这个周末"}),
        ("hujung minggu ni cuaca", {"哪天": "这个周末"}),
        ("hujung minggu depan", {"哪天": "下个周末"}),
        ("外面天气怎么样", {}),
    ]),
    "schedule": ("过多久以后 哪天 几点 重复 每逢 做几次 做到哪天", [
        ("每晚十点半关灯", {"几点": "晚上10:30", "重复": "每天"}),
        ("四十分钟后关风扇", {"过多久以后": {"分钟": 40}}),
        ("every weekday 6.45am switch on the fan", {"几点": "早上6:45", "每逢": ["星期一", "星期二", "星期三", "星期四", "星期五"]}),
        ("明天早上八点开窗帘", {"哪天": "明天", "几点": "早上8:00"}),
        ("tutup lampu dapur esok pukul 8 pagi", {"哪天": "明天", "几点": "早上8:00"}),
        ("setiap Selasa dan Sabtu pukul 5 petang", {"几点": "下午5:00", "每逢": ["星期二", "星期六"]}),
        ("接下来五天早上九点开灯", {"几点": "早上9:00", "重复": "每天", "做几次": 5}),
        ("for three days at 8am open the curtain", {"几点": "早上8:00", "重复": "每天", "做几次": 3}),
        ("from the 25th, every morning at 9am", {"哪天": "25号", "几点": "早上9:00", "重复": "每天"}),
        ("今晚九点关冷气", {"哪天": "今天", "几点": "晚上9:00"}),
        ("every weekend 4pm close the curtains", {"几点": "下午4:00", "每逢": ["星期六", "星期日"]}),
        ("每天下午两点开风扇，到星期五为止", {"几点": "下午2:00", "重复": "每天", "做到哪天": "星期五"}),
        ("sejam lagi tutup lampu", {"过多久以后": {"小时": 1}}),
        ("七点开灯", {"几点": "7:00"}),
        ("每晚睡觉前关灯", {"重复": "每天"}),
        ("到时候帮我关灯", {}),
    ]),
    "move_reminder": ("推迟 提前 哪天 几点 重复", [*_MOVES, ("改成每个星期", {"重复": "每星期"})]),
    "move_calendar": ("推迟 提前 哪天 几点 到几点 做多久", [
        *_MOVES,
        ("改成两个小时", {"做多久": {"小时": 2}}),
        ("改到明天四点到六点", {"哪天": "明天", "几点": "4:00", "到几点": "6:00"}),
    ]),
    "move_schedule": ("推迟 提前 哪天 几点 重复 每逢 做几次 做到哪天", [
        *_MOVES,
        ("改成每个星期五", {"哪天": "星期五", "重复": "每星期"}),
        ("把早上七点开风扇的定时改到八点半", {"几点": "8:30"}),
    ]),
}


@dataclass(frozen=True)
class SpokenTime:
    start: datetime
    end: datetime | None
    whole_days: bool  # only days were named, no hour
    repeat: dict[str, Any] | None = None


@dataclass(frozen=True)
class Schedule:
    first: datetime  # the first time it is done
    repeat: dict[str, Any] | None  # freq and interval, and `days` (0 is Monday) for more than one day of the week
    last: datetime | None  # the last time, when it ends by itself


class TimeReader:
    """`fill` asks the model: (messages, form as a JSON schema) -> the filled form."""

    def __init__(self, fill: Callable[[list[dict[str, str]], dict[str, Any]], dict[str, Any]]) -> None:
        self._fill = fill

    def read(self, kind: str, said: str, now: datetime, old: tuple[datetime, datetime | None] | None = None) -> SpokenTime | None:
        """`old` is where the entry being moved is now."""
        if not said.strip():
            return None
        return on_the_calendar(self._form(f"move_{kind}" if old else kind, said, moving=bool(old)), now, old)

    def read_schedule(self, said: str, now: datetime) -> Schedule | None:
        """For what is to be done once, for some days, or from now on. None when the hour was not said."""
        return on_schedule(self.schedule_form(said), now) if said.strip() else None

    def schedule_form(self, said: str, moving: bool = False) -> dict[str, Any]:
        return self._form("move_schedule" if moving else "schedule", said, moving=moving) if said.strip() else {}

    def _form(self, kind: str, said: str, moving: bool = False) -> dict[str, Any]:
        boxes, examples = FORMS[kind]
        names = boxes.split()
        asked = "\n".join([_TASK, *([_MOVING] if moving else []), *(f"{name}：{_BOXES[name][1]}" for name in names)])
        messages = [{"role": "system", "content": asked}]
        for question, answer in examples:
            messages.append({"role": "user", "content": question})
            messages.append({"role": "assistant", "content": json.dumps(answer, ensure_ascii=False)})
        messages.append({"role": "user", "content": said})
        form = {"type": "object", "properties": {name: _BOXES[name][0] for name in names}, "additionalProperties": False}
        return self._fill(messages, form)


def on_the_calendar(form: dict[str, Any], now: datetime, old: tuple[datetime, datetime | None] | None = None) -> SpokenTime | None:
    """The dates a filled form stands for."""
    form = {name: value for name, value in form.items() if value not in (None, "", {})}
    now = now.replace(tzinfo=None)
    today = datetime.combine(now.date(), time())
    old_start, old_end = old or (None, None)
    freq, interval = _REPEAT.get(form.get("重复"), (None, 1))
    repeat = {"freq": freq, "interval": interval} if freq else None

    if old_start and ("推迟" in form or "提前" in form):
        def moved(moment: datetime) -> datetime:
            return _add(_add(moment, form.get("推迟")), form.get("提前"), -1)

        return SpokenTime(moved(old_start), moved(old_end) if old_end else None, False, repeat)

    first = last = None
    wait = form.get("过多久以后")
    if wait:  # it hears this first; a day filled in after it was a guess
        then = _add(now, wait)
        if "几点" not in form and ("小时" in wait or "分钟" in wait):
            whole_minute = then.replace(second=0, microsecond=0)  # never sooner than was asked for
            return SpokenTime(whole_minute + timedelta(minutes=whole_minute < then), None, False, repeat)
        first = last = datetime.combine(then.date(), time())
    elif form.get("哪天"):
        # 改到星期三 stays in the week of the entry
        near = datetime.combine(old_start.date(), time()) if old_start and form["哪天"].startswith("星期") else today
        first, last = _days(form["哪天"], near, today)
    if first and form.get("到哪天"):
        last = _days(form["到哪天"], today, today)[1]
        last = last if last >= first else max(first, _days(form["到哪天"], first, first)[1])  # 7月2号到4号

    clock = _clock(form.get("几点"))
    if clock is None and old_start is None:
        if (part := _PARTS.get(form.get("时段") or "")) and (last is None or last == first):
            day = first or today
            return SpokenTime(day + timedelta(hours=part[0]), day + timedelta(hours=part[1]), False)
        if first is None:
            return None
        while freq and first <= today:
            first = last = _next(first, repeat)
        # 6月18号，提前两个月提醒我 is the 18th of April, though the hour is still to be asked for.
        if days_ahead := {unit: n for unit, n in (form.get("提早多久提醒") or {}).items() if unit in ("月", "星期", "天")}:
            first = last = _add(first, days_ahead, -1)
        return SpokenTime(first, last, True, repeat)
    if clock is None and first is None and "做多久" not in form and "到几点" not in form and not repeat:
        return None

    if clock is None:
        start = datetime.combine((first or old_start).date(), old_start.time())
    else:
        hour, said_half = clock
        if not said_half:
            hour = _likely_half(hour, now, first, old_start)
        start = (first or datetime.combine((old_start or now).date(), time())) + hour
        if start <= now and old_start is None and not repeat:
            start = _the_next_one(start, form)
    end = None
    if until := _clock(form.get("到几点")):
        end = datetime.combine(start.date(), time()) + until[0]
        while end <= start:  # 三点到五点, or past midnight
            end += timedelta(hours=12)
    elif form.get("做多久"):
        end = _add(start, form["做多久"])
    elif old_end:
        end = start + (old_end - old_start)
    start = _add(start, form.get("提早多久提醒"), -1)
    while repeat and start <= now:
        start = _next(start, repeat)
    return SpokenTime(start, end, False, repeat)


def on_schedule(form: dict[str, Any], now: datetime, old_first: datetime | None = None) -> Schedule | None:
    form = {name: value for name, value in form.items() if value not in (None, "", {}, [])}
    days = sorted({_WEEKDAYS.index(day[-1]) for day in form.pop("每逢", [])})
    times, until = form.pop("做几次", None), form.pop("做到哪天", None)
    explicit_repeat = form.pop("重复", None)
    freq, interval = _REPEAT.get(explicit_repeat, ("daily" if days or until or (times or 1) > 1 else None, 1))
    spoken = on_the_calendar(form, now, (old_first, None) if old_first else None)
    if spoken is None or spoken.whole_days:
        return None
    now_naive = now.replace(tzinfo=None)
    first, repeat = spoken.start, {"freq": freq, "interval": interval} if freq else None
    clock = _clock(form.get("几点"))
    past_midnight = timedelta(days=1 if clock and clock[0] >= timedelta(days=1) else 0)  # 星期五晚上12点
    if days:
        days = sorted((day + past_midnight.days) % 7 for day in days)
        repeat = {"freq": "weekly", "interval": 1, "days": days}
        while first.weekday() not in days:
            first += timedelta(days=1)
    while repeat and first <= now_naive:
        first = next_time(first, repeat)
    if first <= now_naive:
        return None
    ends = []
    if until:
        today = datetime.combine(now.date(), time())
        day = _days(until, today, today)[1]
        day = day if day.date() >= first.date() else _days(until, first, first)[1]
        ends.append(datetime.combine(day, first.time()) + past_midnight)
    if times and repeat:
        ends.append(first)
        for _ in range(times - 1):
            ends[-1] = next_time(ends[-1], repeat)
    last = max(ends, default=None)  # 只做两次 came with 做到哪天：今天 as well, 今晚和明晚 with 做几次：1
    if last and last <= first:
        repeat = last = None
    return Schedule(first, repeat, last)


def next_time(moment: datetime, repeat: dict[str, Any]) -> datetime:
    if not repeat.get("days"):
        return _next(moment, repeat)
    moment += timedelta(days=1)
    while moment.weekday() not in repeat["days"]:
        moment += timedelta(days=1)
    return moment


def _add(moment: datetime, length: dict[str, Any] | None, sign: int = 1) -> datetime:
    """A month goes to the same date, or the last one of a shorter month."""
    length = length or {}
    months = moment.year * 12 + moment.month - 1 + sign * int(length.get("月") or 0)
    year, month = months // 12, months % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day) + sign * timedelta(
        weeks=length.get("星期") or 0, days=length.get("天") or 0, hours=length.get("小时") or 0, minutes=length.get("分钟") or 0
    )


def _next(moment: datetime, repeat: dict[str, Any]) -> datetime:
    return _add(moment, {unit: count * repeat["interval"] for unit, count in _STEP[repeat["freq"]].items()})


def _the_next_one(start: datetime, form: dict[str, Any]) -> datetime:
    """早上八点 said at noon is tomorrow, 星期二 the one next week. 今天早上八点 stays, and is in the past."""
    day = form.get("哪天") or ""
    if not day:
        return start + timedelta(days=1)
    if day.startswith("星期"):
        return start + timedelta(days=7)
    if (numbered := re.fullmatch(_NUMBERED, day)) and not numbered[1] and not numbered[3]:
        return _add(start, {"月": 12 if numbered[2] else 1})
    return start


def _clock(value: str | None) -> tuple[timedelta, bool] | None:
    """晚上7:30 since midnight, and whether the half of the day was said. 晚上12点 belongs to that evening: 24:00."""
    if not value:
        return None
    half, hour, minute = re.fullmatch(r"(\D*)(\d+):(\d\d)", value).groups()
    hour = int(hour)
    if not half and (hour >= 13 or hour == 0):
        return timedelta(hours=hour, minutes=int(minute)), True
    if half == "晚上":
        hour += 12 if hour == 12 or hour >= 5 else 24
    elif half == "下午" or (half == "中午" and hour < 11):
        hour += 12 if hour < 12 else 0
    elif half in ("凌晨", "早上") and hour == 12:
        hour = 0
    return timedelta(hours=hour, minutes=int(minute)), bool(half)


def _likely_half(hour: timedelta, now: datetime, day: datetime | None, old_start: datetime | None) -> timedelta:
    """三点 can be 03:00 or 15:00: nearest to the old hour, else the next one today, else the one in waking hours."""
    if not timedelta(hours=1) <= hour < timedelta(hours=12):
        return hour
    later = hour + timedelta(hours=12)
    if old_start:
        was = timedelta(hours=old_start.hour, minutes=old_start.minute)
        return min((hour, later), key=lambda h: abs(h - was))
    today = datetime.combine(now.date(), time())
    if day in (None, today) and today + hour <= now < today + later:
        return later
    return later if hour < timedelta(hours=7) else hour


def _days(label: str, near: datetime, today: datetime) -> tuple[datetime, datetime]:
    """The first and last day of what was filled in; a weekday or date without more is the next one."""
    if label in _NEAR:
        day = today + timedelta(days=_NEAR[label])
        return day, day
    if numbered := re.fullmatch(_NUMBERED, label):
        year, month, next_month, date = numbered.groups()
        return (_date(year, month, next_month, int(date), today),) * 2
    offset = _WHICH.get(label[:2], 0)
    if label.endswith("月"):
        first = _add(today.replace(day=1), {"月": offset})
        return first, _add(first, {"月": 1}) - timedelta(days=1)
    monday = near - timedelta(days=near.weekday()) + timedelta(days=7 * offset)
    if label.endswith("周末"):
        return monday + timedelta(days=5), monday + timedelta(days=6)
    if label.endswith("星期"):
        return monday, monday + timedelta(days=6)
    day = monday + timedelta(days=_WEEKDAYS.index(label[-1]))
    day += timedelta(days=7 if day < today and offset >= 0 else 0)  # 上个星期五 stays behind
    return day, day


def _date(year: str | None, month: str | None, next_month: str | None, date: int, today: datetime) -> datetime:
    start = today.replace(day=1)
    if next_month:
        start = _add(start, {"月": 1})
    elif year:
        named = {"今年": today.year, "明年": today.year + 1, "后年": today.year + 2}.get(year) or int(year[:4])
        start = start.replace(year=named, month=int(month))
    for months in range(49):  # up to the next 29 February
        first = _add(start, {"月": months})
        if month and first.month != int(month):
            continue
        if date <= calendar.monthrange(first.year, first.month)[1] and (year or first.replace(day=date) >= today):
            return first.replace(day=date)
    raise ValueError(f"no such date: {month}月{date}号")


def say_when(start: str, end: str | None, now: datetime) -> str:
    """12月23日（周三，明天）15:00 到 16:00. The date stays right when the conversation is read again tomorrow."""
    first = datetime.fromisoformat(start).replace(tzinfo=None)
    last = datetime.fromisoformat(end).replace(tzinfo=None) if end else None
    if "T" not in start:
        days = _say_day(first, now)
        return f"{days}全天" if last is None or last.date() == first.date() else f"{days} 到 {_say_day(last, now)}全天"
    day, clock = _say_clock(first)
    said = f"{_say_day(day, now)}{clock}"
    if last is None:
        return said
    last_day, last_clock = _say_clock(last)
    return f"{said} 到 {'' if last_day.date() == day.date() else _say_day(last_day, now)}{last_clock}"


def _say_clock(moment: datetime) -> tuple[datetime, str]:
    """00:00 belongs to the evening before, as people say it: 今天晚上12点, not 明天00:00."""
    if moment.time() == time():
        return moment - timedelta(days=1), "晚上12点"
    return moment, f"{'凌晨' if moment.hour < 5 else ''}{moment:%H:%M}"


def _say_day(day: datetime, now: datetime) -> str:
    near = {0: "，今天", 1: "，明天", 2: "，后天"}.get((day.date() - now.date()).days, "")
    year = f"{day.year}年" if day.year != now.year else ""
    return f"{year}{day.month}月{day.day}日（周{'一二三四五六日'[day.weekday()]}{near}）"


_EVERY = {(freq, interval): label for label, (freq, interval) in _REPEAT.items()}


def say_schedule(schedule: Schedule, now: datetime) -> str:
    """每星期二、六 17:00，到 12月31日（周四）为止."""
    if schedule.repeat is None:
        return f"{say_when(schedule.first.isoformat(), None, now)}，只做一次"
    day, clock = _say_clock(schedule.first)
    late = (schedule.first.date() - day.date()).days
    repeat = schedule.repeat
    every = _EVERY[repeat["freq"], repeat["interval"]]
    if repeat["freq"] == "weekly":
        days = sorted((d - late) % 7 for d in repeat.get("days") or [schedule.first.weekday()])
        every += "的星期" + "、".join(_WEEKDAYS[d] for d in days)
    elif repeat["freq"] == "monthly":
        every += f"{day.day}号"
    elif repeat["freq"] == "yearly":
        every += f"{day.month}月{day.day}号"
    said = f"{every} {clock}"
    if day.date() > now.date() and repeat["freq"] == "daily":
        said += f"，从{_say_day(day, now)}开始"
    if schedule.last:
        said += f"，到{_say_day(schedule.last - timedelta(days=late), now)}为止"
    return said
