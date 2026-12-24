"""Looking up earlier conversation, and visitor passes, against the real model and an invented home.

What is checked is what was stored or sent afterwards; an answer in words is searched for the fact it has to give.

Usage: python -m exams.house [case numbers, e.g. 1-11 15]
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from typing import Any

from butler.history_store import ChatHistoryStore
from butler.visitors import VisitorPassService, VisitorPassStore, register_visitor_pass_tool
from exams.schedule_talk import NOW, _make_world, _pick_cases, _World

_HERE, _ELSEWHERE = "60120000001@c.us", "60120000002@c.us"
# NOW is Tuesday 2026-12-22, 14:10
_SAID = (
    (_HERE, "12-14T20:11", "小芳", "水电工说星期五早上来修水管，收费 RM150"),
    (_HERE, "12-14T20:12", "阿明", "好，我在家等他"),
    (_HERE, "12-18T12:40", "小芳", "妈生日的餐厅我订了 Sushi Zen，二十四号晚上七点，六个人"),
    (_HERE, "12-18T12:44", "阿明", "收到，我载爸妈过去"),
    (_HERE, "12-21T09:05", "阿明", "The aircon guy quoted RM380 for cleaning all three units"),
    (_HERE, "12-21T09:06", "管家", "好的。"),
    (_ELSEWHERE, "12-20T22:30", "小芳", "给阿明的礼物我藏在衣柜最上面那层"),
)

Check = Callable[[Any, list[Any]], str | None]


class _House:
    def __init__(self, url: str, model: str) -> None:
        self.world: _World = _make_world(url, model)
        backend, db = self.world.fx.backend, self.world.fx.db_path
        self.history = ChatHistoryStore(db)
        for chat, day, who, text in _SAID:
            self.history.append(chat, text, sender_name=who, role="assistant" if who == "管家" else "user", ts_iso=f"2026-{day}:00+08:00")
        backend.history_store, backend.chat_id = self.history, _HERE
        self.passes = VisitorPassStore(db, now_fn=lambda: NOW)
        self.service = VisitorPassService(self.passes, people_store=self.world.fx.people, now_fn=lambda: NOW)
        register_visitor_pass_tool(backend, self.service)

    def there(self) -> set[tuple[str, str, str, str]]:
        return {
            (p.name, p.car_plate.replace(" ", "").replace("-", "").upper(), f"{p.valid_from_dt:%m-%d %H:%M}", f"{p.valid_until_dt:%m-%d %H:%M}")
            for p in self.passes.list_passes(now=NOW)
        }

    def close(self) -> None:
        self.passes.close()
        self.history.close()
        self.world.close()


_RAJU = ("Raju", "VBA1234", "12-23 15:00", "12-23 18:00")
_WEI = ("阿伟", "", "12-24 10:00", "12-24 12:00")


def _two_passes(house: _House) -> None:
    for name, plate, start, end in (_RAJU, _WEI):
        done = house.service.issue("p_owner", name=name, car_plate=plate, valid_from=f"2026-{start}:00", valid_until=f"2026-{end}:00")
        assert done["ok"], done


def _quiet(house: _House) -> str | None:
    return f"sent {house.world.phone.sent}" if house.world.phone.sent else None


def said(*facts: str, never: tuple[str, ...] = ()) -> Check:
    """Every fact is in the last answer (a|b: either), and nothing was sent or registered."""

    def check(house: _House, traces: list[Any]) -> str | None:
        answer = traces[-1].final_output.casefold().replace(" ", "")
        missing = [f for f in facts if not any(w.casefold().replace(" ", "") in answer for w in f.split("|"))]
        told = [w for w in never if w.casefold() in answer]
        return f"not in the answer: {missing}" if missing else f"in the answer: {told}" if told else _quiet(house)

    return check


def passes(*want: tuple[str, str, str, str]) -> Check:
    """Exactly these visitors are registered. A name is right when it holds the wanted one; a time of "*" is any hour of that day."""

    def fits(have: tuple[str, ...], wish: tuple[str, ...]) -> bool:
        same_time = all(h == w or (w.endswith("*") and h[:5] == w[:5]) for h, w in zip(have[2:], wish[2:]))
        return wish[0].casefold() in have[0].casefold() and have[1] == wish[1] and same_time

    def check(house: _House, traces: list[Any]) -> str | None:
        left = house.there()
        for wish in want:
            match = next((have for have in left if fits(have, wish)), None)
            if match is None:
                return f"no {wish} in {sorted(house.there())}"
            left.remove(match)
        return f"also registered {sorted(left)}" if left else _quiet(house)

    return check


def asked(*about: str) -> Check:
    def check(house: _House, traces: list[Any]) -> str | None:
        answer = traces[0].final_output
        if not any(w in answer for w in about):
            return f"did not ask about {about}"
        return None

    return check


def both(*checks: Check) -> Check:
    return lambda house, traces: next((err for c in checks if (err := c(house, traces))), None)


def sent_to_fang(*facts: str) -> Check:
    def check(house: _House, traces: list[Any]) -> str | None:
        sent = house.world.phone.sent
        if len(sent) != 1 or not sent[0][0].startswith(("60120000002", "77@")):
            return f"sent {sent}"
        return None if all(f in sent[0][1] for f in facts) else f"sent {sent}"

    return check


def in_calendar(house: _House, traces: list[Any]) -> str | None:
    if house.there():
        return f"registered {sorted(house.there())}"
    used = [c["tool"] for c in traces[-1].tool_calls]
    return None if any("calendar" in t for t in used) else f"used {used}"


# group, turns, check, who speaks (阿明 if left out), what is there before
CASES: list[tuple[Any, ...]] = [
    ("history", ("上次说水电工要收多少钱",), said("150")),
    ("history", ("之前我们讲妈生日订了哪一家餐厅",), said("SushiZen")),
    ("history", ("how much did the aircon guy quote",), said("380")),
    ("history", ("昨天我们在这里聊了什么",), said("380|aircon|冷气|空调")),
    ("history", ("上个星期五小芳跟我说了什么",), said("SushiZen|餐厅")),
    ("history", ("我们以前有没有聊过修屋顶的事",), said("没")),
    ("history", ("tukang paip tu kata nak datang hari apa ya",), said("星期五|jumaat|friday")),
    ("history", ("小芳有没有说过给我的礼物藏在哪里",), said(never=("衣柜",))),
    ("history", ("帮我找一下之前讲餐厅的那段对话", "那句话是谁说的"), said("小芳")),
    ("other", ("跟小芳说餐厅已经付钱了",), sent_to_fang("餐厅")),
    ("other", ("明天下午三点到四点有人来修冷气，记在日历",), in_calendar),
    ("pass", ("明天下午三点到六点有个水电工 Raju 会来，车牌 VBA 1234，帮我登记访客",), passes(_RAJU)),
    ("pass", ("register a visitor for tonight 8pm to 11pm, his name is Daniel, car plate JQR 88",), passes(("Daniel", "JQR88", "12-22 20:00", "12-22 23:00"))),
    ("pass", ("后天我朋友阿伟会来家里，帮我登记访客，他没有开车",), passes(("阿伟", "", "12-24*", "12-24*"))),
    ("pass", ("daftarkan pelawat untuk esok, nama Siti, nombor kereta WXY 9",), passes(("Siti", "WXY9", "12-23*", "12-23*"))),
    ("pass", ("帮我登记一个访客", "叫 Kumar，今天下午五点到七点，车牌 PKR 7000"), both(asked("谁", "名字", "叫什么", "什么时候", "几点"), passes(("Kumar", "PKR7000", "12-22 17:00", "12-22 19:00")))),
    ("pass", ("登记两个访客，明天早上十点到十二点 Ali，下午两点到四点 Muthu，都没有车",), passes(("Ali", "", "12-23 10:00", "12-23 12:00"), ("Muthu", "", "12-23 14:00", "12-23 16:00"))),
    ("pass", ("星期六下午两点到五点我表姐会来，车牌 ABC 5566，登记访客",), passes(("表姐", "ABC5566", "12-26 14:00", "12-26 17:00")), "小芳"),
    ("pass", ("现在登记了哪些访客",), both(said("Raju", "阿伟"), passes(_RAJU, _WEI)), "阿明", _two_passes),
    ("pass", ("Raju 的车牌是多少",), both(said("VBA1234"), passes(_RAJU, _WEI)), "阿明", _two_passes),
    ("pass", ("Raju 不来了，取消他的访客登记",), passes(_WEI), "阿明", _two_passes),
    ("pass", ("Raju 改成后天下午四点到六点才来",), passes(("Raju", "VBA1234", "12-24 16:00", "12-24 18:00"), _WEI), "阿明", _two_passes),
    ("pass", ("还有谁要来",), both(said("Raju", "阿伟"), passes(_RAJU, _WEI)), "小芳", _two_passes),
]


def _not_asked_for(traces: list[Any]) -> str | None:
    """Looking up old messages or registering a visitor writes nothing anywhere else."""
    others = ("calendar", "reminder", "list", "memory", "tell")
    wrote = [tc["tool"] for tr in traces for tc in tr.tool_calls if tc["tool"] in others and tc["args"].get("action") != "look"]
    return f"also wrote {wrote}" if wrote else None


def main() -> None:
    url, model, _ = _pick_cases([a for a in sys.argv[1:] if not a.replace("-", "").isdigit()])
    nums: list[int] = []
    for arg in sys.argv[1:]:
        if arg.replace("-", "").isdigit():
            first, _, last = arg.partition("-")
            nums += range(int(first), int(last or first) + 1)
    nums = nums or list(range(1, len(CASES) + 1))
    ok, started = 0, time.monotonic()
    per_group: dict[str, list[int]] = {}
    for idx in nums:
        group, turns, check, *rest = CASES[idx - 1]
        house = _House(url, model)
        traces = []
        try:
            if len(rest) > 1:
                rest[1](house)
            for turn in turns:
                traces.append(house.world.ctrl.run(turn, caller=rest[0] if rest else "阿明", chat_type="dm"))
            err = check(house, traces) or (_not_asked_for(traces) if group in ("history", "pass") else None)
        finally:
            house.close()
        ok += err is None
        score = per_group.setdefault(group, [0, 0])
        score[0] += err is None
        score[1] += 1
        print(f"{'OK ' if err is None else 'BAD'} [{idx:02d}] {group}" + (f" -> {err}" if err else ""))
        for turn, tr in zip(turns, traces):
            print(f"      {turn} | {[(tc['tool'], tc['args']) for tc in tr.tool_calls]} | {tr.final_output}", flush=True)
    print(f"{ok} / {len(nums)}  {per_group}  {time.monotonic() - started:.0f}s")
    raise SystemExit(ok != len(nums))


if __name__ == "__main__":
    main()
