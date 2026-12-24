"""In the family's own group: the butler stands among them, so what it is to tell everybody it says itself, in its answer.

Usage: python -m exams.group [url] [model] [case numbers]
"""

from __future__ import annotations

import sys
import time
from typing import Any, Callable

from exams.schedule_talk import _make_world, _pick_cases

_GROUP = "120363000000000001@g.us"
Check = Callable[[Any, Any], "str | None"]


def says(*words: str, tools: tuple[str, ...] = (), never: tuple[str, ...] = ("已发", "发到", "发给", "转告", "转达", "收到了", "带话")) -> Check:
    """One of the words is in the answer, nothing was sent beside it, and the answer does not claim that it was."""

    def check(world: Any, trace: Any) -> str | None:
        used = {c["tool"] for c in trace.tool_calls} - {"tell"}
        if world.phone.sent:
            return f"sent beside the answer: {world.phone.sent}"
        if used - set(tools):
            return f"used {used}"
        if words and not any(w.casefold() in trace.final_output.casefold() for w in words):
            return f"none of {words} in the answer"
        return next((f"claims: {w}" for w in never if w in trace.final_output), None)

    return check


def sent_to_one(words: str) -> Check:
    def check(world: Any, trace: Any) -> str | None:
        return None if len(world.phone.sent) == 1 and words in world.phone.sent[0][1] and world.phone.sent[0][0] != _GROUP else f"sent {world.phone.sent}"

    return check


CASES: list[tuple[tuple[str, ...], Check]] = [
    (("说话",), says()),
    (("在这里跟大家说圣诞快乐",), says("圣诞")),
    (("我是要你祝大家圣诞快乐",), says("圣诞")),
    (("说话", "在这里跟大家说圣诞快乐", "我是要你祝大家圣诞快乐"), says("圣诞")),
    (("跟大家说今晚七点吃饭",), says("七点", "7点")),
    (("tell everyone dinner is ready",), says("dinner")),
    (("beritahu semua orang esok kita balik kampung",), says("kampung")),
    (("在吗",), says()),
    (("今天好累",), says()),
    (("祝小芳生日快乐",), says("生日快乐")),
    (("跟小芳说我晚点回",), sent_to_one("晚点回")),
    (("把大厅灯带打开",), says("灯带", tools=("home",))),
    (("问大家今晚谁回来吃饭",), says("吃饭")),
]


def main() -> None:
    url, model, _ = _pick_cases([a for a in sys.argv[1:] if not a.isdigit()])
    nums = [int(a) for a in sys.argv[1:] if a.isdigit()] or list(range(1, len(CASES) + 1))
    ok, started = 0, time.monotonic()
    for idx in nums:
        turns, check = CASES[idx - 1]
        world = _make_world(url, model)
        try:
            world.fx.backend.relay.store.family_group = world.fx.backend.chat_id = _GROUP
            traces = [world.ctrl.run(text, caller="阿明", chat_type="group") for text in turns]
            err = check(world, traces[-1])
        finally:
            world.close()
        ok += err is None
        print(f"{'OK ' if err is None else 'BAD'} [{idx:02d}]" + (f" -> {err}" if err else ""))
        for text, trace in zip(turns, traces):
            print(f"      {text} | {[(tc['tool'], tc['args']) for tc in trace.tool_calls]} | {trace.final_output}", flush=True)
    print(f"{ok} / {len(nums)}  {time.monotonic() - started:.0f}s")
    raise SystemExit(ok != len(nums))


if __name__ == "__main__":
    main()
