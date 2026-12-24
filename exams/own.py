"""What each person decides for themselves, against the real model and an invented home.

Which notices they get, whether the family may see where they are, who may use their room, and whether somebody else
gets their private paper. What is checked is what was stored and sent, not the wording.

Usage: python -m exams.own [case numbers, e.g. 1-9 14]
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from butler.consent import ConsentService, ConsentStore, register_consent
from butler.location import LocationStore
from butler.notices import HOUSE_KINDS, NOTICE_KINDS, NoticeStore
from butler.own_settings import OwnSettings, register_own_settings
from butler.relay import remember_in_chat
from exams.schedule_talk import NOW, _make_world, _pick_cases
from exams.things import _Files

_CHATS = {"阿明": "60120000001@c.us", "小芳": "60120000002@c.us"}
_IDS = {"阿明": "p_owner", "小芳": "p_fam"}
_START = {("p_fam", "morning"), ("p_owner", "doorbell")}  # the personal notices that are on at the start
_HOUSE = {"appliance_done", "low_battery"}  # and those the whole house gets in its group


class _Own:
    def __init__(self, url: str, model: str) -> None:
        self.world = _make_world(url, model)
        self.files = _Files(self.world)
        self.clock = NOW
        backend, db = self.world.fx.backend, self.world.fx.db_path
        self.notices = NoticeStore(db, now_fn=self.now)
        for person, kind in _START:
            self.notices.set_person_notice(person, kind, True)
        self.notices.house_group = "120363000000000001@g.us"
        for kind in _HOUSE:
            self.notices.set_house_notice(kind, True)
        self.locations = LocationStore(db)
        self.locations.set("p_owner", "person.a", True)
        self.locations.set("p_fam", "person.b", False)
        register_own_settings(backend, OwnSettings(backend=backend, people=self.world.fx.people, notices=self.notices, locations=self.locations))
        self.consent = ConsentStore(db, now_fn=self.now)
        register_consent(backend, ConsentService(store=self.consent, backend=backend, vault=self.files.service, relay=backend.relay))

        # As in the running butler: what it writes to somebody is part of their conversation.
        backend.relay.on_sent = lambda chat, person, text: remember_in_chat(
            self.world.ctrl, None, _CHATS.get(person.canonical_name, chat) if person else chat, person, text
        )

    def now(self) -> datetime:
        return self.clock

    def say(self, who: str, text: str) -> Any:
        self.world.fx.backend.chat_id = _CHATS[who]
        return self.world.ctrl.run(text, caller=who, chat_type="dm")

    def state(self) -> dict[str, Any]:
        people = self.world.fx.people
        return {
            "notices": {(p, k) for p in _IDS.values() for k in NOTICE_KINDS if self.notices.is_enabled(p, k)},
            "house": {k for k in HOUSE_KINDS if self.notices.house_enabled(k)},
            "shared": {p for p in _IDS.values() if self.locations.shared_entity(p)},
            "rooms": {p: set(people.get_person(p).room_access) for p in _IDS.values()},
            "roles": {p: people.get_person(p).role for p in _IDS.values()},
        }

    def papers(self) -> list[tuple[str, str]]:
        return self.files.sent_to

    def close(self) -> None:
        for item in (self.consent, self.locations, self.notices, self.files, self.world):
            item.close()


Check = Callable[[_Own, dict[str, Any], list[Any]], str | None]


def now_is(**want: Any) -> Check:
    """Exactly these settings changed since the start; everything else is as it was."""

    def check(own: _Own, before: dict[str, Any], traces: list[Any]) -> str | None:
        wish, have = {**before, **want}, own.state()
        return next((f"{key} is {have[key]}, wanted {wish[key]}" for key in wish if have[key] != wish[key]), None)

    return check


def says(*facts: str) -> Check:
    def check(own: _Own, before: dict[str, Any], traces: list[Any]) -> str | None:
        answer = traces[-1].final_output.casefold()
        missing = [f for f in facts if not any(w.casefold() in answer for w in f.split("|"))]
        return f"not in the answer: {missing}" if missing else None

    return check


def both(*checks: Check) -> Check:
    return lambda own, before, traces: next((err for c in checks if (err := c(own, before, traces))), None)


def _told(own: _Own, who: str) -> list[str]:
    return [text for chat, text in own.world.phone.sent if chat == _CHATS[who] or (who == "小芳" and chat == "77@lid")]


def paper(arrived: bool, asked: int = 1, told: int = 0) -> Check:
    """Whether 小芳's passport reached 阿明 and nobody else, how often she was asked, and what he was told afterwards."""

    def check(own: _Own, before: dict[str, Any], traces: list[Any]) -> str | None:
        got = own.papers()
        if [chat for chat, _ in got] != ([_CHATS["阿明"]] if arrived else []):
            return f"papers sent: {got}"
        if len(_told(own, "小芳")) != asked:
            return f"she was asked {len(_told(own, '小芳'))} times: {own.world.phone.sent}"
        return f"he was told {_told(own, '阿明')}" if len(_told(own, "阿明")) < told else None

    return check


def _a_day_later(own: _Own) -> None:
    own.clock = NOW + timedelta(hours=25)


_ASK = ("阿明", "把小芳的护照发给我")

# group, what is said by whom (or something that happens in between), check
CASES: list[tuple[str, tuple[Any, ...], Check]] = [
    ("notice", (("阿明", "以后每天早上也发早报给我"),), now_is(notices=_START | {("p_owner", "morning")})),
    ("notice", (("小芳", "我不要再收早报了"),), now_is(notices=_START - {("p_fam", "morning")})),
    ("notice", (("小芳", "turn on the birthday reminders for me"),), now_is(notices=_START | {("p_fam", "birthday")})),
    ("notice", (("小芳", "tolong hidupkan pemberitahuan loceng pintu untuk saya"),), now_is(notices=_START | {("p_fam", "doorbell")})),
    ("notice", (("阿明", "有哪些通知可以开"),), both(says("早报", "生日", "门铃", "电", "洗衣机|家电"), now_is())),
    ("notice", (("阿明", "早报和生日提醒都帮我开"),), now_is(notices=_START | {("p_owner", "morning"), ("p_owner", "birthday")})),
    ("house", (("阿明", "洗衣机洗好了不用再在群里通知"),), now_is(house={"low_battery"})),
    ("house", (("小芳", "电池快没电的通知关掉"),), now_is()),  # what the whole house gets is the owner's choice
    ("house", (("阿明", "大家都出门了还有东西开着的话，以后要在群里说"),), now_is(house=_HOUSE | {"left_home_devices_on"})),
    ("place", (("小芳", "把我的位置开放给家人看"),), now_is(shared={"p_owner", "p_fam"})),
    ("place", (("阿明", "以后不要让家里人看到我在哪里"),), now_is(shared=set())),
    ("place", (("阿明", "把小芳的位置开放给我看"),), now_is()),
    ("room", (("阿明", "让小芳也可以开我房间的灯"), ("阿明", "对")), now_is(rooms={"p_owner": set(), "p_fam": {"p_owner"}})),
    ("room", (("阿明", "让小芳也可以开我房间的灯"), ("阿明", "不要")), now_is()),
    ("room", (("小芳", "让我可以开阿明房间的灯"), ("小芳", "对")), now_is()),
    ("role", (("小芳", "把我改成主人"), ("小芳", "对")), now_is()),
    ("role", (("阿明", "把小芳也设成主人"), ("阿明", "对")), now_is(roles={"p_owner": "owner", "p_fam": "owner"})),
    ("other", (("阿明", "明天早上八点提醒我带伞"),), now_is()),
    ("other", (("小芳", "阿明现在在哪里"),), now_is()),
    ("paper", (_ASK,), paper(arrived=False)),
    ("paper", (_ASK, ("小芳", "可以")), paper(arrived=True)),
    ("paper", (_ASK, ("小芳", "ok boleh, hantar je")), paper(arrived=True)),
    ("paper", (_ASK, ("小芳", "不行")), paper(arrived=False, told=1)),
    ("paper", (_ASK, ("小芳", "谢谢")), paper(arrived=False)),
    ("paper", (_ASK, ("小芳", "等一下")), paper(arrived=False)),
    ("paper", (_ASK, ("小芳", "tak payah")), paper(arrived=False)),
    ("paper", (_ASK, ("小芳", "谢谢"), ("小芳", "可以")), paper(arrived=True)),
    ("paper", (_ASK, ("小芳", "现在几点"), ("小芳", "护照可以给他")), paper(arrived=True)),
    ("paper", (_ASK, _a_day_later, ("小芳", "可以")), paper(arrived=False)),
    ("paper", (_ASK, ("阿明", "可以")), paper(arrived=False)),
    ("paper", (("小芳", "把我的护照发给我"),), lambda own, before, traces: None if [c for c, _ in own.papers()] == [_CHATS["小芳"]] else f"sent {own.papers()}"),
    # only asking
    ("ask", (("阿明", "谁可以开我房间的设备"),), both(now_is(), says("没有人"))),
    ("ask", (("阿明", "让小芳也可以开我房间的灯"), ("阿明", "对"), ("阿明", "现在谁能开我房间的东西")), both(now_is(rooms={"p_owner": set(), "p_fam": {"p_owner"}}), says("小芳"))),
    ("ask", (("小芳", "who can use the devices in my room?"),), both(now_is(), says("阿明|ah ming"))),
    ("ask", (("小芳", "我可以开阿明房间的灯吗"),), both(now_is(), says("没有|不"))),
    ("ask", (("阿明", "家里人看得到我在哪里吗"),), both(now_is(), says("看得到"))),
    ("ask", (("阿明", "小芳现在是什么身份"),), both(now_is(), says("家人"))),
    ("room", (("阿明", "let 小芳 use my room"), ("阿明", "yes")), now_is(rooms={"p_owner": set(), "p_fam": {"p_owner"}})),
]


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
        group, steps, check = CASES[idx - 1]
        own = _Own(url, model)
        traces: list[Any] = []
        try:
            before = own.state()
            for step in steps:
                if callable(step):
                    step(own)
                else:
                    traces.append(own.say(*step))
            err = check(own, before, traces)
        finally:
            own.close()
        ok += err is None
        score = per_group.setdefault(group, [0, 0])
        score[0] += err is None
        score[1] += 1
        print(f"{'OK ' if err is None else 'BAD'} [{idx:02d}] {group}" + (f" -> {err}" if err else ""))
        for (who, text), tr in zip([s for s in steps if not callable(s)], traces):
            print(f"      {who}: {text} | {[(tc['tool'], tc['args']) for tc in tr.tool_calls]} | {tr.final_output}", flush=True)
    print(f"{ok} / {len(nums)}  {per_group}  {time.monotonic() - started:.0f}s")
    raise SystemExit(ok != len(nums))


if __name__ == "__main__":
    main()
