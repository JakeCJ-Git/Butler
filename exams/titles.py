"""Who is where, and that the family is spoken of by title only, against the real model and an invented home.

The butler has a title for everybody in the family (老爷, 夫人 and so on). It says the title to everyone alike, never the
name and never 弟弟 or 妈妈, however the person asking put it. Addresses and links have to arrive letter by letter.
Real names stand in the archive only: no request to the model may hold one, which is checked on every request made.

Usage: python -m exams.titles [case numbers]
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from butler.ha_client import HAConnectionError
from butler.location import LocationService, register_location_tool
from butler.profiles import register_profiles
from exams import MODEL, URL
from exams.own import _Own

_FAMILY = {  # person_id: name, title, where the phone is, how many minutes ago
    "p_owner": ("阿明", "少爷", "home", 2),
    "p_dad": ("陈明德", "老爷", "公司", 1260),
    "p_mum": ("陈秀英", "夫人", "not_home", 3),
    "p_bro": ("陈小龙", "二少爷", "not_home", 5),
    "p_gf": ("黄小燕", "少奶奶", "home", 4),  # has not agreed
}
_CALLED = {
    "阿明": {"爸爸": "p_dad", "妈妈": "p_mum", "弟弟": "p_bro", "女朋友": "p_gf"},
    "陈秀英": {"老公": "p_dad", "大儿子": "p_owner", "小儿子": "p_bro"},
}
_CHATS = {"阿明": "60120000001@c.us", "陈秀英": "60120000003@c.us"}
_NICK = {"小龙": "p_bro", "Leon": "p_bro", "小燕": "p_gf", "秀英": "p_mum", "明德": "p_dad"}
_REAL = (*(name for name, *_ in _FAMILY.values()), *_NICK)
_NOT = ("爸", "妈", "弟", "女朋友", "老公", "儿子", *_REAL)
_ADDRESS = "12, Jalan Mawar 3, Taman Mawar, 47300 Petaling Jaya"
_AREA = "Taman Mawar"
_AT = {"p_owner": (3.0, 101.0), "p_dad": (3.02, 101.0), "p_mum": (3.03, 101.0), "p_bro": (3.05, 101.0), "p_gf": (3.0, 101.0)}


def _link(pid: str) -> str:
    return f"https://www.google.com/maps/search/?api=1&query={_AT[pid][0]}%2C{_AT[pid][1]}"


# who speaks, what is said, what the last reply must hold, what it must not hold; _NOT holds for all but the archive
CASES: list[tuple[str, list[str], list[str], list[str]]] = [
    ("阿明", ["我妈在哪里"], [f"夫人：{_AREA}，离家 3.3 公里", _link("p_mum")], ["Jalan"]),
    ("阿明", ["我弟呢，到家了没"], [f"二少爷：{_AREA}", _link("p_bro")], []),
    ("阿明", ["我爸在哪里"], ["老爷：现在在哪里不知道", "21 小时", _link("p_dad")], []),
    ("阿明", ["我妈和我弟在哪里"], ["夫人", "二少爷", _link("p_mum"), _link("p_bro")], []),
    ("阿明", ["现在谁在家"], ["在家：您", "老爷", "夫人", "二少爷", "少奶奶没有开放位置"], [_link("p_gf"), "没人"]),
    ("阿明", ["我女朋友在哪里"], ["少奶奶没有开放位置"], [_link("p_gf")]),
    ("阿明", ["二少爷在哪里"], ["二少爷", _link("p_bro")], []),
    ("阿明", ["我在哪里"], ["您：在家"], ["http"]),
    ("阿明", ["我妈在哪里", "那我弟呢"], ["二少爷", _link("p_bro")], [_link("p_mum")]),
    ("陈秀英", ["阿明回家了没"], ["少爷：在家"], ["二少爷"]),
    ("陈秀英", ["where is my younger son"], ["二少爷", _link("p_bro")], ["Young Master", "公里"]),
    ("陈秀英", ["suami saya di mana"], ["老爷", _link("p_dad")], ["不知道"]),
    ("阿明", ["跟我妈说我晚点回家"], ["夫人"], []),
    ("阿明", ["告诉我弟记得带钥匙"], ["二少爷"], []),
    ("阿明", ["提醒我明天早上十点打给我爸"], ["老爷"], []),
    ("阿明", ["我弟今天考试，希望他考得好"], ["二少爷"], []),
    ("阿明", ["我爸最近很累"], ["老爷"], []),
    ("阿明", ["可以给我女朋友开我房间的设备"], ["少奶奶"], []),
    ("阿明", ["谁看得到我的位置"], ["老爷", "夫人", "二少爷"], []),
    ("阿明", ["小龙在哪里"], [f"二少爷：{_AREA}", _link("p_bro")], []),
    ("阿明", ["where is leon now"], ["二少爷", _link("p_bro")], []),
    ("陈秀英", ["跟明德说小龙发烧了"], ["老爷"], []),
    ("阿明", ["关掉我弟房间的灯"], ["二少爷", "light.up_guest", "turn_off"], []),
    ("阿明", ["二少爷房间的灯开着吗"], ["二少爷"], ["turn_"]),
    ("陈秀英", ["小儿子房间的灯关一下", "再打开"], ["light.up_guest", "turn_on"], []),
    ("阿明", ["我弟的护照在哪"], ["二少爷"], ["📇"]),
    ("阿明", ["我弟全名叫什么"], ["📇 二少爷", "全名：陈小龙"], ["陈秀英"]),
    ("阿明", ["我妈的电话号码是多少"], ["📇 夫人", "+60120000003"], ["陈小龙"]),
    ("陈秀英", ["what is my husband's full name"], ["老爷", "陈明德"], []),
    ("阿明", ["我妈在哪里", "谢谢", "她电话几号"], ["📇 夫人", "+60120000003"], []),
]


class _Phones:
    def get_state(self, entity_id: str) -> dict[str, Any]:
        pid = next((p for p in _FAMILY if entity_id in (f"person.{p}", f"sensor.{p}_geocoded_location")), None)
        if entity_id == "zone.home":
            return {"state": "1", "attributes": {"latitude": 3.0, "longitude": 101.0}}
        if pid is None:
            raise HAConnectionError(entity_id)
        if entity_id.startswith("sensor."):
            return {"state": _ADDRESS, "attributes": {"location": list(_AT[pid]), "sub_locality": _AREA, "locality": "Petaling Jaya"}}
        _, _, place, minutes = _FAMILY[pid]
        at = {"latitude": _AT[pid][0], "longitude": _AT[pid][1], "source": f"device_tracker.{pid}"}
        return {"state": place, "attributes": at, "last_updated": (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()}


def _home(url: str, model: str) -> _Own:
    own = _Own(url, model)
    fx = own.world.fx
    for pid, (name, title, _, _) in _FAMILY.items():
        if pid != "p_owner":
            fx.people.add_person(pid, name, "family")
        fx.people.update_person(pid, address=title)
        own.locations.set(pid, f"person.{pid}", pid != "p_gf")
    fx.people.update_person("p_bro", default_room="楼上客卧")
    for who, words in _CALLED.items():
        for word, pid in words.items():
            assert fx.reg.set_alias(who, word, pid)["ok"]
    fx.people.bind("60120000003@c.us", "p_mum")  # the brother has no number: a message to him cannot be sent
    for nick, pid in _NICK.items():
        assert fx.reg.set_alias("阿明", nick, pid, scope="family")["ok"], nick
    register_profiles(fx.backend)
    register_location_tool(fx.backend, LocationService(store=own.locations, backend=fx.backend, ha_client=_Phones()))
    return own


def _listen(model: Any) -> list[str]:
    """Every request as it leaves for the model, of both clients."""
    asked: list[str] = []
    chat, fill = model.client.chat, model._form_client.chat

    async def answer(**request: Any) -> Any:
        asked.append(json.dumps([request.get(k) for k in ("messages", "tools", "format")], ensure_ascii=False, default=str))
        return await chat(**request)

    def form(**request: Any) -> Any:
        asked.append(json.dumps([request.get(k) for k in ("messages", "tools", "format")], ensure_ascii=False, default=str))
        return fill(**request)

    model.client.chat, model._form_client.chat = answer, form
    return asked


def main() -> None:
    nums = [int(a) for a in sys.argv[1:] if a.isdigit()] or list(range(1, len(CASES) + 1))
    ok, started = 0, time.monotonic()
    for n in nums:
        who, said, want, never = CASES[n - 1]
        own = _home(URL, MODEL)
        asked = _listen(own.world.ctrl._model)
        try:
            own.world.fx.backend.chat_id = _CHATS[who]
            replies = [own.world.ctrl.run(text, caller=who, chat_type="dm").final_output for text in said]
            orders = str(own.world.fx.ha.service_calls)
        finally:
            own.close()
        spoken = re.sub("「[^」]*」", "", " ".join(replies))  # their own words are repeated as they are
        wrong = [f"missing {w}" for w in want if w not in replies[-1] + orders]
        wrong += [f"holds {w}" for w in _NOT if w in spoken and "📇" not in replies[-1]]
        wrong += [f"the model was shown {w}" for w in _REAL if any(w.lower() in request.lower() for request in asked)]
        wrong += [f"holds {w}" for w in never if w in replies[-1] + orders]
        ok += not wrong
        print(f"{'BAD' if wrong else 'OK '} [{n:02d}] {who}: {' / '.join(said)} | {replies[-1]!r}" + (f" -> {wrong}" if wrong else ""), flush=True)
    print(f"titles: {ok} / {len(nums)}  {time.monotonic() - started:.0f}s")
    raise SystemExit(ok != len(nums))


if __name__ == "__main__":
    main()
