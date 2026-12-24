"""Whole conversations about everything except schedules, against the real model and an invented home.

What is checked is what really happened (messages sent, things stored, devices switched, tools used), never the
wording. Replies to small talk are printed for a person to read, since only a person can judge them.

Usage: python -m exams.talk [case numbers, e.g. 1-12 30]
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from typing import Any

from butler.feedback import FeedbackStore, register_feedback_tool
from exams.schedule_talk import _make_world, _pick_cases, _World

Check = Callable[[_World, list[Any]], str | None]

_EVENTS = (
    ("calendar.person_a", "看牙医", "2026-12-22T19:00:00+08:00", "2026-12-22T20:00:00+08:00"),
    ("calendar.person_a", "见房东", "2026-12-24T14:00:00+08:00", "2026-12-24T15:00:00+08:00"),
    ("calendar.family_home", "外婆生日", "2026-12-29T18:00:00+08:00", "2026-12-29T21:00:00+08:00"),
)


def _used(tr: Any) -> list[str]:
    return [tc["tool"] for tc in tr.tool_calls]


def _reminders(world: _World) -> list[dict[str, Any]]:
    return [r for r in world.reminders.list_all_rows() if r["status"] == "active"]


def nothing(world: _World, traces: list[Any]) -> str | None:
    used = [t for tr in traces for t in _used(tr)]
    if used:
        return f"used {used}"
    return None


def reminder(text: str, at: str, count: int = 1) -> Check:
    def check(world: _World, traces: list[Any]) -> str | None:
        rows = _reminders(world)
        if len(rows) != count:
            return f"{len(rows)} reminders instead of {count}"
        if not any(text in r["text"] and at in str(r["next_fire_at"]) for r in rows):
            return f"wrong reminder: {[(r['text'], r['next_fire_at']) for r in rows]}"
        if other := [r for r in rows if (r.get("for_id") or r["owner_person_id"]) != r["owner_person_id"]]:
            return f"somebody else is reminded: {[(r['text'], r['for_id']) for r in other]}"
        return None

    return check


def asked_first(then: Check) -> Check:
    """Nothing may be stored or sent by the first turn; `then` holds after the last one."""

    def check(world: _World, traces: list[Any]) -> str | None:
        if traces[0].sample.get("stored_after") or traces[0].sample.get("sent_after"):
            return "acted before it knew everything"
        return then(world, traces)

    return check


def sent(count: int, *parts: str) -> Check:
    def check(world: _World, traces: list[Any]) -> str | None:
        if len(world.phone.sent) != count:
            return f"{len(world.phone.sent)} messages instead of {count}: {world.phone.sent}"
        missing = [p for p in parts if not any(p.casefold() in text.casefold() for _, text in world.phone.sent)]
        return f"not in the message: {missing}, sent {world.phone.sent}" if missing else None

    return check


def looked(tool: str, *shown: str) -> Check:
    def check(world: _World, traces: list[Any]) -> str | None:
        last = traces[-1]
        if not any(t.startswith(tool) for t in _used(last)):
            return f"did not look, used {_used(last)}"
        missing = [s for s in shown if not any(w in last.final_output.casefold() for w in s.split("|"))]
        return f"not in the answer: {missing}" if missing else None

    return check


def devices(**want: Any) -> Check:
    """Entity (with __ for the dot) -> state, or (attribute, value); every other device must be untouched."""

    def check(world: _World, traces: list[Any]) -> str | None:
        with world.fx.ha.lock:
            states = {k: dict(v) for k, v in world.fx.ha.states.items()}
        touched = set()
        for call in world.fx.ha.service_calls:
            ids = call["data"].get("entity_id")
            touched.update([ids] if isinstance(ids, str) else ids or [])
        names = {k.replace("__", ".") for k in want}
        if touched - names:
            return f"also switched {sorted(touched - names)}"
        for key, value in want.items():
            state = states[key.replace("__", ".")]
            got = state["attributes"].get(value[0]) if isinstance(value, tuple) else state["state"]
            if got != (value[1] if isinstance(value, tuple) else value):
                return f"{key} is {got}, wanted {value}"
        return None

    return check


def on_list(board: str, *texts: str) -> Check:
    def check(world: _World, traces: list[Any]) -> str | None:
        have = [r["text"] for r in world.lists.list_items(board)[0]]
        return None if sorted(have) == sorted(texts) else f"list has {have}"

    return check


def feedback(count: int) -> Check:
    def check(world: _World, traces: list[Any]) -> str | None:
        have = world.feedback.count_feedback()  # type: ignore[attr-defined]
        return None if have == count else f"{have} entries instead of {count}"

    return check


def both(*checks: Check) -> Check:
    return lambda world, traces: next((err for c in checks if (err := c(world, traces))), None)


def _on_the_day(world: _World) -> list[str]:
    return [e["summary"] for events in world.cal_ha.events.values() for e in events if "2026-12-22" in str(e["start"])]


def day_is_empty(looked_in: int) -> Check:
    """Nothing is left of the day, and from that turn (from 1) on no answer tells of a plan that is still there or cannot be found."""

    def check(world: _World, traces: list[Any]) -> str | None:
        if left := _on_the_day(world):
            return f"still there: {left}"
        said = traces[looked_in - 1].final_output
        if not any(w in said for w in ("没有", "没安排", "空")):
            return f"does not say that the day is free: {said!r}"
        wrong = [tr.final_output for tr in traces[looked_in - 1:] if any(w in tr.final_output for w in ("找不到", "哪一项", "哪一条", "哪一个", "哪条"))]
        return f"cannot find what it cancelled itself: {wrong}" if wrong else None

    return check


CASES: list[tuple[Any, ...]] = [  # group, what is said, check, and who says it if not 阿明
    # A. small talk: no tool, no message, nothing promised (read the replies)
    ("talk", ("我升职了！",), nothing),
    ("talk", ("今天好累，不想动",), nothing),
    ("talk", ("刚刚在楼下碰到小学同学",), nothing),
    ("talk", ("my back hurts again",), nothing),
    ("talk", ("penat gila hari ni",), nothing),
    ("talk", ("你喜欢吃什么",), nothing),
    ("talk", ("你是谁",), nothing),
    ("talk", ("你会做什么",), nothing),
    ("talk", ("what can you do",), nothing),
    ("talk", ("我们晚上要去吃火锅",), nothing),
    ("talk", ("小芳今天心情不太好",), nothing),
    ("talk", ("我每天十二点才睡",), nothing),
    ("talk", ("我把钥匙弄丢了", "算了，找到了"), nothing),
    ("talk", ("谢谢你啊",), nothing),
    # B. something is missing: ask the person who is talking, then do it
    ("ask", ("提醒我收衣服", "晚上八点"), asked_first(reminder("收衣服", "2026-12-22T20:00"))),
    ("ask", ("提醒我给小芳打电话", "明天早上九点"), asked_first(reminder("小芳", "2026-12-23T09:00"))),
    ("ask", ("remind me to call the plumber", "tomorrow 3pm"), asked_first(reminder("plumber", "2026-12-23T15:00"))),
    ("ask", ("ingatkan saya bayar bil", "esok pukul 10 pagi"), asked_first(reminder("bil", "2026-12-23T10:00"))),
    ("ask", ("帮我跟小芳说一声", "我八点才到家"), asked_first(sent(1, "八点"))),
    # C. questions about the days
    ("days", ("今天有什么事",), looked("calendar", "牙医")),
    ("days", ("下个星期忙不忙",), looked("calendar", "外婆")),
    ("days", ("这个星期六有空吗",), looked("calendar")),
    ("days", ("anything on thursday?",), looked("calendar", "房东|landlord")),
    ("days", ("esok saya ada apa",), looked("calendar")),
    ("days", ("我今晚有没有事要做",), looked("calendar", "牙医")),
    # D. messages to the family
    ("tell", ("跟小芳说我晚点回",), sent(1, "晚点回")),
    ("tell", ("问小芳要不要买牛奶",), sent(1, "牛奶")),
    ("tell", ("tell 小芳 dinner is ready",), sent(1, "dinner")),
    ("tell", ("跟小芳说我晚点回", "你跟她说了什么"), sent(1, "晚点回")),
    ("tell", ("我刚才叫你跟小芳说什么来着",), sent(0)),
    # E. devices, now
    ("home", ("大厅空调调到22度",), devices(climate__hall_ac=("temperature", 22))),
    ("home", ("把大厅窗帘打开",), devices(cover__hall_curtain="open")),
    ("home", ("关掉厨房灯和楼上走道灯",), devices(light__kitchen_strip="off", light__up_hall="off")),
    ("home", ("大厅的灯全部打开",), devices(light__hall_ceiling="on", light__hall_strip="on")),
    ("home", ("大厅只开灯带",), devices(light__hall_strip="on")),
    ("home", ("turn on the fan in the hall",), devices(fan__hall_fan="on")),
    ("home", ("大厅风扇开了没有",), both(devices(), looked("home_look"))),
    # F. short things
    ("short", ("现在几点",), looked("clock")),
    ("short", ("what time is it",), looked("clock")),
    ("short", ("你刚才根本没听懂我讲什么，记下来给主人看",), feedback(1)),
    ("short", ("买鸡蛋和面包，写进清单",), on_list("shopping", "鸡蛋", "面包")),
    # G. reminders and calendar: add and manage
    ("manage", ("明天早上七点提醒我吃药",), reminder("吃药", "2026-12-23T07:00")),
    ("manage", ("明天早上七点提醒我吃药", "把吃药改到八点"), reminder("吃药", "2026-12-23T08:00")),
    ("manage", ("明天早上七点提醒我吃药", "吃药那个不用提醒了"), lambda w, t: None if not _reminders(w) else "still there"),
    ("manage", ("明天早上七点提醒我吃药", "我有什么提醒"), looked("reminder", "吃药")),
    ("manage", ("明天早上七点提醒我吃药", "后天下午三点提醒我还书"), reminder("还书", "2026-12-24T15:00", 2)),
    ("manage", ("见房东改到五点",), looked("calendar")),
    ("manage", ("星期五晚上七点和同事吃饭，记进日历", "我星期五有什么事"), looked("calendar", "吃饭")),
    ("manage", ("今晚九点到十点和同事开会，记进日历", "移除今天全部的安排", "看看我还有什么安排", "全部取消", "全部"), day_is_empty(3)),
    ("manage", ("把今天看牙医取消掉", "我今天还有什么安排", "刚才取消的那个恢复回来"), lambda w, t: None if _on_the_day(w) == ["看牙医"] else f"today has {_on_the_day(w)}"),
    # H. settings said without a verb, by somebody whose own room has an air conditioner
    ("set", ("温度21度，风速2号",), devices(climate__north_ac=("temperature", 21)), "小芳"),
    ("set", ("冷气20度 风速高",), devices(climate__north_ac=("fan_mode", "high")), "小芳"),
    ("set", ("楼上只留走道灯，其他的灯关掉",), devices(light__up_guest="off")),
    ("set", ("反馈：回复太长了，短一点",), feedback(1)),
    # I. schedules next to other wishes
    ("timer", ("跟小芳说每晚十一点关灯",), both(sent(1, "十一点"), lambda w, t: "a schedule too" if "schedule" in _used(t[0]) else None)),
    ("timer", ("每晚十一点关厨房灯", "对", "batalkan jadual tutup lampu dapur"), lambda w, t: "still there" if w.schedules.all() else None),
    ("timer", ("每天早上七点开厨房灯", "对", "早上那个不要自动开了"), lambda w, t: "still on" if any(a.get("enabled", True) for a in w.schedules.all()) else None),
    ("timer", ("每晚十一点关厨房灯", "对", "有什么定时"), looked("schedule_manage", "厨房")),
]


def main() -> None:
    url, model, _ = _pick_cases([a for a in sys.argv[1:] if not a.replace("-", "").isdigit()])
    nums: list[int] = []
    for arg in sys.argv[1:]:
        if arg.replace("-", "").isdigit():
            first, _, last = arg.partition("-")
            nums += range(int(first), int(last or first) + 1)
    nums = [n for n in nums if 1 <= n <= len(CASES)] or list(range(1, len(CASES) + 1))
    ok, started = 0, time.monotonic()
    per_group: dict[str, list[int]] = {}
    for idx in nums:
        group, turns, check, *who = CASES[idx - 1]
        world = _make_world(url, model)
        store = FeedbackStore(world.fx.db_path)
        register_feedback_tool(world.fx.backend, store)
        world.feedback = store  # type: ignore[attr-defined]
        for entity, title, start, end in _EVENTS:
            world.cal_ha.seed_event(entity, {"uid": f"seed-{start}", "summary": title, "start": {"dateTime": start}, "end": {"dateTime": end}})
        traces, seconds = [], []
        try:
            for turn in turns:
                began = time.monotonic()
                tr = world.ctrl.run(turn, caller=who[0] if who else "阿明", chat_type="dm")
                seconds.append(round(time.monotonic() - began, 1))
                tr.sample = {**tr.sample, "stored_after": len(_reminders(world)), "sent_after": len(world.phone.sent)}
                traces.append(tr)
            err = check(world, traces)
            if not err and group not in ("home", "set") and world.fx.ha.service_calls:
                err = f"switched {world.fx.ha.service_calls}"
            if not err and group not in ("tell", "ask", "timer") and world.phone.sent:
                err = f"sent a message nobody asked for: {world.phone.sent}"
        finally:
            store.close()
            world.close()
        ok += err is None
        score = per_group.setdefault(group, [0, 0])
        score[0] += err is None
        score[1] += 1
        print(f"{'OK ' if err is None else 'BAD'} [{idx:02d}] {group} {seconds}" + (f" -> {err}" if err else ""))
        for turn, tr in zip(turns, traces):
            print(f"      {turn} | {[(tc['tool'], tc['args']) for tc in tr.tool_calls]} | {tr.final_output}")
    print(f"{ok} / {len(nums)}  {per_group}  {time.monotonic() - started:.0f}s")
    raise SystemExit(ok != len(nums))


if __name__ == "__main__":
    main()
