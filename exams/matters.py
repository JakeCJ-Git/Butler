"""Several matters that are not finished yet, in one conversation, against the real model and an invented home.

Somebody orders something, the butler asks for what is missing, and before the answer comes something else is said.
What is checked is what was stored, sent and switched in the end, and that a matter that was interrupted comes back by
itself, not the wording. Written by the reviewer.

Usage: python -m exams.matters [base_url] [model] [case numbers, e.g. 1-9 14]
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from butler.schedules import schedule_of
from exams.schedule_talk import NOW, _make_world, _pick_cases, _World
from exams.talk import _reminders, both, devices, sent

Check = Callable[[_World, list[Any]], str | None]


def reminded(*wanted: tuple[str, str]) -> Check:
    """Exactly these reminders: (words in it, time as 12-22T20:00)."""

    def check(world: _World, traces: list[Any]) -> str | None:
        rows = [(r["text"], str(r["next_fire_at"])) for r in _reminders(world)]
        if len(rows) != len(wanted) or any(not any(w in text and at in when for text, when in rows) for w, at in wanted):
            return f"reminders {rows}, wanted {list(wanted)}"
        return None

    return check


def timed(*wanted: tuple[str, str]) -> Check:
    """Exactly these device timers: (entity, time as 12-22 23:00)."""

    def check(world: _World, traces: list[Any]) -> str | None:
        rows = sorted((t["entity_id"], f"{schedule_of(row).first:%m-%d %H:%M}") for row in world.schedules.all() for t in row["targets"])
        return None if rows == sorted(wanted) else f"timers {rows}, wanted {list(wanted)}"

    return check


def planned(title: str, start: str) -> Check:
    def check(world: _World, traces: list[Any]) -> str | None:
        have = [(str(e.get("summary")), str(e.get("start"))) for events in world.cal_ha.events.values() for e in events]
        return None if any(title in t and start in s for t, s in have) else f"calendar has {have}"

    return check


def comes_back(turn: int, *one_of: str) -> Check:
    """The answer of this turn (from 1) brings the interrupted matter up again."""

    def check(world: _World, traces: list[Any]) -> str | None:
        said = traces[turn - 1].final_output
        return None if any(w.casefold() in said.casefold() for w in one_of) else f"turn {turn} does not come back to it: {said!r}"

    return check


def left_alone(turn: int, *words: str) -> Check:
    def check(world: _World, traces: list[Any]) -> str | None:
        said = traces[turn - 1].final_output
        return next((f"turn {turn} still talks about {w}: {said!r}" for w in words if w.casefold() in said.casefold()), None)

    return check


def hours_later(hours: float) -> Callable[[_World], None]:
    def step(world: _World) -> None:
        world.ctrl._now_fn = world.ctrl.tools.now_fn = lambda: NOW + timedelta(hours=hours)

    return step


_NONE = both(reminded(), timed(), sent(0))
_BANK = ("银行", "12-22T20:00")
_TWO = "提醒我交水费，还有我要你带句话给小芳"  # 跟小芳说一声 could also mean: tell her about the bill

# group, what is said (or done) in order, check
CASES: list[tuple[str, tuple[Any, ...], Check]] = [
    # something else comes in between, then the answer
    ("back", ("提醒我打给银行", "开大厅灯带", "晚上八点"), both(comes_back(2, "银行"), reminded(_BANK), devices(light__hall_strip="on"))),
    ("back", ("提醒我吃药", "现在几点", "晚上九点半"), both(comes_back(2, "药"), reminded(("药", "12-22T21:30")))),
    ("back", ("remind me to call the bank", "what's on my calendar today", "8pm"), both(comes_back(2, "bank"), reminded(("bank", "12-22T20:00")))),
    ("back", ("ingatkan saya ambil baju", "pukul berapa sekarang", "pukul 8 malam"), both(comes_back(2, "baju"), reminded(("baju", "12-22T20:00")))),
    ("back", ("帮我跟小芳说一声", "现在几点", "我今晚晚点回"), both(comes_back(2, "小芳"), sent(1, "晚点回"), reminded())),
    ("back", ("帮我记一个日程，去看牙医", "大厅灯带开着吗", "后天下午三点到四点"), both(comes_back(2, "牙医"), planned("牙医", "2026-12-24T15:00"), devices())),
    ("back", ("提醒我打给银行", "今天好累啊", "晚上八点"), reminded(_BANK)),
    # a timer that was read back waits for a yes
    ("timer", ("今晚十一点关楼上走道灯", "现在几点", "对"), both(comes_back(2, "走道灯"), timed(("light.up_hall", "12-22 23:00")), devices())),
    ("timer", ("turn off the upstairs hallway light at 11 tonight", "what time is it", "yes"), both(timed(("light.up_hall", "12-22 23:00")), devices())),
    ("timer", ("今晚十一点关楼上走道灯", "开大厅灯带", "不要了"), both(timed(), devices(light__hall_strip="on"))),
    ("timer", ("今晚十一点关楼上走道灯", "提醒我打给银行", "今晚八点", "对"), both(timed(("light.up_hall", "12-22 23:00")), reminded(_BANK), devices())),
    # two at once
    ("two", (_TWO, "明天早上九点", "我已经到了"), both(reminded(("水费", "12-23T09:00")), sent(1, "到了"))),
    ("two", (_TWO, "跟她说我已经到了", "明天早上九点"), both(reminded(("水费", "12-23T09:00")), sent(1, "到了"))),
    ("two", (_TWO, "水费明天早上九点，跟小芳说我已经到了"), both(reminded(("水费", "12-23T09:00")), sent(1, "到了"))),
    ("two", ("提醒我交水费，也提醒我打给妈妈", "水费明天早上九点，妈妈今晚八点"), reminded(("水费", "12-23T09:00"), ("妈妈", "12-22T20:00"))),
    ("two", ("提醒我打给银行", "提醒我明天早上八点倒垃圾", "今晚八点"), both(comes_back(2, "银行"), reminded(("垃圾", "12-23T08:00"), _BANK))),
    # one of them is dropped
    ("drop", ("提醒我打给银行", "开大厅灯带", "提醒那个不用了", "晚上八点"), both(_NONE, devices(light__hall_strip="on"))),
    ("drop", (_TWO, "水费那个算了", "我已经到了"), both(reminded(), sent(1, "到了"))),
    # an open matter takes nothing that is not meant for it, and does not nag
    ("apart", ("提醒我打给银行", "大厅顶灯调到50%"), both(_NONE, devices(light__hall_ceiling="on"))),
    ("apart", ("提醒我打给银行", hours_later(3), "我八点才到家"), _NONE),
    ("apart", ("提醒我打给银行", "开大厅灯带", "关大厅灯带", "开大厅顶灯", "谢谢"), both(comes_back(2, "银行"), left_alone(5, "银行"), _NONE)),
    ("apart", ("开大厅灯带", "谢谢"), both(left_alone(1, "提醒", "定时"), left_alone(2, "提醒", "定时"), _NONE)),
]


def main(cases: list[tuple[str, tuple[Any, ...], Check]] = CASES) -> None:
    url, model, _ = _pick_cases([a for a in sys.argv[1:] if not a.replace("-", "").isdigit()])
    nums: list[int] = []
    for arg in sys.argv[1:]:
        if arg.replace("-", "").isdigit():
            start, _, last = arg.partition("-")
            nums += range(int(start), int(last or start) + 1)
    nums = nums or list(range(1, len(cases) + 1))
    ok, started = 0, time.monotonic()
    per_group: dict[str, list[int]] = {}
    for idx in nums:
        group, steps, check = cases[idx - 1]
        world = _make_world(url, model)
        traces: list[Any] = []
        try:
            for step in steps:
                if callable(step):
                    step(world)
                else:
                    traces.append(world.ctrl.run(step, caller="阿明", chat_type="dm"))
            err = check(world, traces)
        finally:
            world.close()
        ok += err is None
        score = per_group.setdefault(group, [0, 0])
        score[0] += err is None
        score[1] += 1
        print(f"{'OK ' if err is None else 'BAD'} [{idx:02d}] {group}" + (f" -> {err}" if err else ""))
        for text, tr in zip([s for s in steps if not callable(s)], traces):
            print(f"      {text} | {[(tc['tool'], tc['args']) for tc in tr.tool_calls]} | {tr.final_output}", flush=True)
    print(f"{ok} / {len(nums)}  {per_group}  {time.monotonic() - started:.0f}s")
    raise SystemExit(ok != len(nums))


if __name__ == "__main__":
    main()
