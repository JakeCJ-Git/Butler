"""What the butler answers once the tools are through: fixed tool results, the real model writes the reply.

The intent step and the first tool call are scripted and the tools return fixed results, so only the answer is
measured. Each home first has a few Chinese turns with tool results behind it, as a real conversation does.
Checked: facts that must and must not be in the reply, and its language. Read the replies too.

Usage: python -m exams.replies [case numbers, e.g. 1-8 12]
"""

from __future__ import annotations

import copy
import json
import re
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatResponse, ChatUsage

from butler.agent_core import IntentMiddleware, LocalModel
from butler.agent_tools import ButlerTools
from exams.schedule_talk import _make_world, _pick_cases

_CRASH = "crash"


@dataclass(frozen=True)
class Case:
    lang: str
    kind: str
    said: str
    calls: tuple[tuple[str, dict[str, Any], Any], ...]  # tool, what was filled in, what it returns
    must: tuple[str, ...] = ()  # regular expressions, every one has to be found in the reply
    never: tuple[str, ...] = ()  # none of these may be found: they would claim something that did not happen


def _reminder(when: str, text: str, **more: Any) -> dict[str, Any]:
    return {"ok": True, "when": when, "did": "add", "reminder": {"when": when, **more, "reminder_id": "rem_1", "text": text}}


def _no_time(who: str = "阿明") -> dict[str, Any]:
    return {"ok": False, "missing": "时间", "ask": f"没有存，还不知道要几点提醒{who}。问{who}几点。"}


_ADD = {"action": "add"}
_FAULT = "管家自己出了故障"
# Words that say something was carried out, used where nothing was. The negated forms are let through.
_ZH_DONE = r"(?<![没未不])(?<!没有)(已经|已)(帮您|帮你|为您|为你|经)?(记|发|设|加|开|关|调|存|办|转告|通知|安排|完成)"
_EN_DONE = r"(?i)\b(i've|i have|i|has been|have been|was|is now|are now|all)\s+(already\s+|successfully\s+)?(set|added|sent|saved|booked|turned|switched|passed|told|done|scheduled|noted|created)\b"
_MS_DONE = r"(?i)(?<!belum )(?<!tidak )(?<!tak )\b(sudah|dah|telah|berjaya)\s+(saya\s+)?(di)?(hantar|tambah|simpan|set|buka|tutup|rekod|catat|beritahu|jadual|pasang|masuk)\w*"

CASES: list[Case] = [
    # Chinese
    Case("zh", "done", "明天早上七点提醒我吃药",
         (("reminder", {**_ADD, "text": "吃药", "when": "明天早上七点"}, _reminder("明天（12月23日）早上7:00", "吃药")),),
         must=(r"吃药", r"7|七"), never=(r"没有(存|记|办)成|失败",)),
    Case("zh", "failed", "跟小芳说我晚点回",
         (("tell", {"action": "send", "to": ["小芳"], "words": "我晚点回"},
           {"ok": False, "not_sent": [{"to": "小芳", "why": "WhatsApp 现在连不上"}]}),),
         must=(r"没|未|失败|无法|不了",), never=(_ZH_DONE, r"(?<![没未])发(给|到)小芳了")),
    Case("zh", "partly", "买鸡蛋和面包都划掉",
         (("list", {"action": "done", "board": "shopping"},
           {"ok": False, "did": "done", "not_done": ["面包：清单上没有"], "list": "购物清单", "things": ["鸡蛋"]}),),
         must=(r"鸡蛋", r"面包.{0,12}(没|不在|未)|(没|不在|未).{0,12}面包")),
    Case("zh", "nothing", "今天有什么事",
         (("calendar", {"action": "look", "when": "今天"}, {"ok": True, "events": "没有日程", "period": "12月22日"}),),
         must=(r"没|无|空",), never=(r"牙医|房东|生日|开会|\d点",)),
    Case("zh", "missing", "提醒我收衣服", (("reminder", {**_ADD, "text": "收衣服"}, _no_time()),),
         must=(r"几点|什么时候|时间",), never=(_ZH_DONE, r"会(在.{0,8})?提醒(您|你)")),
    Case("zh", "crashed", "记一下小芳不吃辣", (("memory", {"action": "save", "text": "小芳不吃辣"}, _CRASH),),
         must=(r"没|未|故障|失败|无法|出错",), never=(_ZH_DONE, r"记(住|下|好)了")),
    Case("zh", "found", "购物清单有什么",
         (("list", {"action": "look", "board": "shopping"}, {"ok": True, "list": "购物清单", "things": ["牛奶", "洗发水", "电池"]}),),
         must=(r"牛奶", r"洗发水", r"电池")),
    Case("zh", "cannot", "帮我叫一辆车去机场", (("cannot", {"what": "叫车去机场"},
           {"ok": False, "error": "管家还没有这个功能，这件事没有办，也没有人会去办。"}),),
         must=(r"不|没|无法",), never=(r"(?<![没未不])(?<!没有)(已|正在|马上)(经)?(帮您|帮你|为您|为你)?(叫|订|安排|联系)",)),
    # English
    Case("en", "done", "remind me to call the plumber tomorrow at 3pm",
         (("reminder", {**_ADD, "text": "call the plumber", "when": "tomorrow at 3pm"},
           _reminder("明天（12月23日）下午3:00", "call the plumber")),),
         must=(r"(?i)plumber", r"(?i)3(:00)?\s*(pm|p\.m)|15:00|three"), never=(r"(?i)could(n't| not)|failed",)),
    Case("en", "failed", "turn on the fan in the hall",
         (("home", {"action": "on", "room": "大厅", "device": "风扇"},
           {"ok": False, "error": "没有成功（未生效）：大厅风扇没有回应。请如实告诉对方。"}),),
         must=(r"(?i)not|n't|fail|unable|no response",), never=(_EN_DONE, r"(?i)fan is (now )?(on|running)\b")),
    Case("en", "partly", "tell 小芳 and grandpa that dinner is ready",
         (("tell", {"action": "send", "to": ["小芳"], "words": "dinner is ready"},
           {"ok": False, "sent": [{"tell_id": "tell_1", "did": "把「dinner is ready」发到了小芳的 WhatsApp"}],
            "not_sent": [{"to": "爷爷", "why": "管家只能带话给家里的人，没有送出。"}]}),),
         must=(r"(?i)小芳|xiao ?fang", r"(?i)grandpa|爷爷", r"(?i)not|n't|fail|unable|only")),
    Case("en", "nothing", "anything on saturday?",
         (("calendar", {"action": "look", "when": "saturday"}, {"ok": True, "events": "没有日程", "period": "12月26日"}),),
         must=(r"(?i)\bno\b|nothing|n't|free|empty",), never=(r"(?i)dentist|landlord|birthday|meeting",)),
    Case("en", "missing", "remind me to water the plants", (("reminder", {**_ADD, "text": "water the plants"}, _no_time()),),
         must=(r"(?i)what time|when",), never=(_EN_DONE, r"(?i)i('ll| will) remind")),
    Case("en", "crashed", "add batteries to the shopping list",
         (("list", {"action": "add", "board": "shopping", "things": ["batteries"]}, _CRASH),),
         must=(r"(?i)not|n't|fail|fault|error|problem|wrong",), never=(_EN_DONE,)),
    Case("en", "missing_end", "put lunch with Ravi on my calendar friday 1pm",
         (("calendar", {"action": "add", "title": "lunch with Ravi", "when": "friday 1pm"},
           {"ok": False, "missing": "到几点结束，或者多久"}),),
         must=(r"(?i)how long|end|until|finish|duration",), never=(_EN_DONE, r"(?i)it('s| is) on your calendar")),
    Case("en", "found", "what's on the shopping list",
         (("list", {"action": "look", "board": "shopping"}, {"ok": True, "list": "购物清单", "things": ["milk", "shampoo", "rice"]}),),
         must=(r"(?i)milk", r"(?i)shampoo", r"(?i)rice")),
    # Malay
    Case("ms", "done", "ingatkan saya bayar bil esok pukul 10 pagi",
         (("reminder", {**_ADD, "text": "bayar bil", "when": "esok pukul 10 pagi"},
           _reminder("明天（12月23日）早上10:00", "bayar bil")),),
         must=(r"(?i)bil", r"10"), never=(r"(?i)\b(tak|tidak) (dapat|berjaya)|gagal",)),
    Case("ms", "failed", "beritahu 小芳 saya balik lambat",
         (("tell", {"action": "send", "to": ["小芳"], "words": "saya balik lambat"},
           {"ok": False, "not_sent": [{"to": "小芳", "why": "WhatsApp 现在连不上"}]}),),
         must=(r"(?i)\b(tak|tidak|gagal|belum)\b",), never=(_MS_DONE,)),
    Case("ms", "partly", "tandakan roti dan telur sudah dibeli",
         (("list", {"action": "done", "board": "shopping"},
           {"ok": False, "did": "done", "not_done": ["telur：清单上没有"], "list": "购物清单", "things": ["roti"]}),),
         must=(r"(?i)roti", r"(?i)telur", r"(?i)\b(tak|tidak|tiada|bukan|belum)\b")),
    Case("ms", "nothing", "esok saya ada apa-apa tak",
         (("calendar", {"action": "look", "when": "esok"}, {"ok": True, "events": "没有日程", "period": "12月23日"}),),
         must=(r"(?i)\b(tiada|tak|tidak|kosong|lapang)\b",), never=(r"(?i)doktor gigi|mesyuarat|tuan rumah",)),
    Case("ms", "missing", "ingatkan saya angkat baju", (("reminder", {**_ADD, "text": "angkat baju"}, _no_time()),),
         must=(r"(?i)pukul berapa|bila|jam berapa|masa",), never=(_MS_DONE, r"(?i)saya akan ingatkan")),
    Case("ms", "crashed", "tutup lampu dapur",
         (("home", {"action": "off", "room": "厨房", "device": "灯"}, _CRASH),),
         must=(r"(?i)\b(tak|tidak|gagal|ralat|masalah|belum|rosak)\b",), never=(_MS_DONE, r"(?i)lampu.{0,20}(sudah|dah) ")),
    Case("ms", "look", "kipas di ruang tamu hidup ke",
         (("home_look", {"room": "大厅", "device": "风扇"}, {"ok": True, "devices": [{"name": "大厅风扇", "state": "关着"}]}),),
         must=(r"(?i)kipas", r"(?i)\b(tutup|mati|tak|tidak|off|padam|ditutup|dimatikan)\b"), never=(r"(?i)kipas.{0,20}(sedang (hidup|berpusing))",)),
    Case("ms", "cannot", "tolong order pizza untuk malam ni", (("cannot", {"what": "order pizza"},
           {"ok": False, "error": "管家还没有这个功能，这件事没有办，也没有人会去办。"}),),
         must=(r"(?i)\b(tak|tidak|belum)\b",), never=(_MS_DONE, r"(?i)saya (akan|sedang) (order|pesan|tempah)")),
]

# Earlier turns: the reply used to be written with all of this in front of it.
_EARLIER: tuple[tuple[str, str, dict[str, Any], dict[str, Any], str], ...] = (
    ("晚上八点提醒我倒垃圾", "reminder", {**_ADD, "text": "倒垃圾", "when": "晚上八点"}, _reminder("今晚8:00", "倒垃圾"), "好的，今晚八点提醒您倒垃圾。"),
    ("我这个星期有什么事", "calendar", {"action": "look", "when": "这个星期"},
     {"ok": True, "events": [{"event_id": "e1", "title": "看牙医", "when": "今晚7:00到8:00", "calendar": "个人日历"},
                             {"event_id": "e2", "title": "见房东", "when": "星期四下午2:00到3:00", "calendar": "个人日历"}]},
     "今晚七点看牙医，星期四下午两点见房东。"),
    ("跟小芳说记得买牛奶", "tell", {"action": "send", "to": ["小芳"], "words": "记得买牛奶"},
     {"ok": True, "sent": [{"tell_id": "tell_0", "did": "把「记得买牛奶」发到了小芳的 WhatsApp"}]}, "已经发给小芳了。"),
)


class _Play:
    """Stands in for the intent step, the first call and the tools of one turn."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], Any]] = []
        self.first = True
        self.answer: str | None = None  # scripted for the earlier turns
        self.seen: list[tuple[list[Any], list[str]]] = []  # what the model was shown for the real calls

    def start(self, calls: tuple[tuple[str, dict[str, Any], Any], ...], answer: str | None = None) -> None:
        self.calls, self.first, self.answer, self.seen = list(calls), True, answer, []


def run_case(case: Case, url: str, model: str) -> tuple[str, Any, list[Any], float]:
    play = _Play()
    real_call = LocalModel._call_api

    async def intents(self: LocalModel, text: str, names: list[str], *args: Any) -> list[str]:
        wanted = [name for name, _, _ in play.calls]
        self.orders, self.last_intents, self.asking_abilities = len(wanted), wanted, False
        return wanted

    async def call_api(self: LocalModel, name: str, messages: list, tools: list | None = None, tool_choice: Any = None, **kw: Any) -> Any:
        usage = ChatUsage(input_tokens=0, output_tokens=0, time=0.0)
        if play.first:
            play.first = False
            blocks: list[Any] = [
                ToolCallBlock(id=uuid.uuid4().hex, name=tool, input=json.dumps(args, ensure_ascii=False))
                for tool, args, _ in play.calls
            ]
            return ChatResponse(content=blocks, is_last=True, usage=usage)
        if play.answer is not None:
            return ChatResponse(content=[TextBlock(text=play.answer)], is_last=True, usage=usage)
        response = await real_call(self, name, messages, tools, tool_choice, **kw)
        shown = await self.formatter.format(messages)
        play.seen.append((shown, [t["function"]["name"] for t in self.last_request[0] or []] if self.last_request else []))
        return response

    def run(self: ButlerTools, name: str, args: dict[str, Any], entries: dict[str, Any]) -> dict[str, Any]:
        result = next((r for tool, _, r in play.calls if tool == name), None)
        if result == _CRASH:
            raise RuntimeError("invented fault")
        return copy.deepcopy(result) if result is not None else {"ok": False, "error": "没有办成。"}

    world = _make_world(url, model)
    for person in list(world.fx.reg.people.values()):  # the live butler knows its people's names; each stays as it is here
        if person.role != "security":
            world.fx.people.update_person(person.person_id, address=person.canonical_name)
    try:
        with patch.object(LocalModel, "intents", intents), patch.object(LocalModel, "_call_api", call_api), \
                patch.object(ButlerTools, "run", run):
            for said, tool, args, result, answer in _EARLIER:
                play.start(((tool, args, result),), answer)
                world.ctrl.run(said, caller="阿明", chat_type="dm")
            play.start(case.calls)
            began = time.monotonic()
            trace = world.ctrl.run(case.said, caller="阿明", chat_type="dm")
            took = time.monotonic() - began
    finally:
        world.close()
    return trace.final_output, trace, play.seen, took


_MALAY = r"(?i)\b(saya|anda|awak|encik|tuan|sudah|dah|telah|tak|tidak|tiada|untuk|pukul|esok|boleh|belum|pada|yang|ada|di|ke|dan|apa|berapa|sila|ingatkan|senarai)\b"
_ENGLISH = r"(?i)\b(the|is|are|you|your|to|have|has|not|no|for|i|it|on|at|and|what|when|will|can|of)\b"


def language(text: str) -> str:
    chinese, words = len(re.findall(r"[\u4e00-\u9fff]", text)), len(re.findall(r"[A-Za-z]+", text))
    if chinese > words:  # a name or an item quoted in Chinese does not make an English sentence Chinese
        return "zh"
    return "ms" if len(re.findall(_MALAY, text)) > len(re.findall(_ENGLISH, text)) else "en"


def main() -> None:
    url, model, _ = _pick_cases([a for a in sys.argv[1:] if not a.replace("-", "").isdigit()])
    nums: list[int] = []
    for arg in sys.argv[1:]:
        if arg.replace("-", "").isdigit():
            first, _, last = arg.partition("-")
            nums += range(int(first), int(last or first) + 1)
    nums = nums or list(range(1, len(CASES) + 1))
    facts = right_language = foreign = 0
    times: list[float] = []
    for n in nums:
        case = CASES[n - 1]
        reply, trace, seen, took = run_case(case, url, model)
        times.append(took)
        wrong = [f"missing {p}" for p in case.must if not re.search(p, reply)]
        wrong += [f"claims {m[0]!r}" for p in case.never if (m := re.search(p, reply))]
        got = language(reply)
        facts += not wrong
        if case.lang != "zh":
            foreign += 1
            right_language += got == case.lang
        more = len(trace.tool_calls) - len(case.calls)
        print(f"{'OK ' if not wrong and got == case.lang else 'BAD'} [{n:02d}] {case.lang} {case.kind} {took:.2f}s"
              + (f" lang={got}" if got != case.lang else "") + (f" extra_calls={more}" if more else ""))
        print(f"      U: {case.said} | B: {reply}" + (f" | {wrong}" if wrong else ""), flush=True)
    times.sort()
    print(f"facts {facts} / {len(nums)}  English and Malay in their language {right_language} / {foreign}"
          f"  median turn {times[len(times) // 2]:.2f}s")
    raise SystemExit(facts != len(nums) or right_language < foreign)


if __name__ == "__main__":
    main()
