"""The five tools the model sees. They take the person's own words; code turns them into exact values."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from .agent_files import file_tool, run_file_tool
from .agent_home import as_ordered, copy_out, dark_is_off, device_order, home_look_tool, home_tool, is_kind, join, plan_home, reachable_devices, run_home, say_nicknames, whole_or_own
from .consent import consent_tool, run_consent
from .own_names import lent_until, names_tool, run_names
from .own_settings import allow_tool, notice_tool, run_allow, run_notice
from .relay import FAMILY_GROUP
from .schedules import schedule_of
from .time_reader import _EVERY, _WEEKDAYS, Schedule, SpokenTime, TimeReader, on_schedule, on_the_calendar, say_schedule, say_when

_WHEN = "对方说的时间，从原话里一字不差抄下来，不要换算，不要补充；对方没说就不填"
_CALENDARS = {"personal": "个人日历", "family": "家庭日历"}


def _text(description: str, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "description": description, **extra}


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "input_schema": {"type": "object", "properties": properties, "required": required},
    }


CALENDAR = _tool(
    "calendar",
    "日历。add 新增，change 修改，later 往后推，earlier 提前（多久写 how_long），cancel 取消，restore 恢复刚取消的，look 查看某段时间有什么安排（when 写对方问的那段时间）。",
    {
        "action": {"type": "string", "enum": ["add", "change", "later", "earlier", "cancel", "restore", "look"]},
        "event_id": _text("add、look 以外都要填，取自之前的结果"),
        "title": _text("日程名称"),
        "when": _text(_WHEN),
        "how_long": _text("对方说的时长，照抄原话；对方没说就不填"),
        "family": {"type": "boolean", "description": "新增时，对方说是家庭日历或全家的事才填 true"},
    },
    ["action"],
)
REMINDER = _tool(
    "reminder",
    "到时间提醒对方，或提醒家里另一个人。add 新增（时间还没说也可以先 add，会告诉你缺什么），change 修改，later 往后推，earlier 提前（多久写 how_long），cancel 取消，restore 恢复刚取消的，look 查看已有的提醒。",
    {
        "action": {"type": "string", "enum": ["add", "change", "later", "earlier", "cancel", "restore", "look"]},
        "reminder_id": _text("add、look 以外都要填，取自之前的结果"),
        "text": _text("提醒什么事"),
        "when": _text(_WHEN + "；重复的也照抄"),
        "how_long": _text("往后推或提前多久，照抄原话"),
    },
    ["action"],
)
_NO_SUCH = "没有这一样"
LISTS = _tool(
    "list",
    "家里共用的清单。",
    {
        "action": {
            "type": "string",
            "enum": ["add", "done", "remove", "look"],
            "description": "done = 买好了、做完了、付了；remove = 不要了、删掉",
        },
        "board": {
            "type": "string",
            "enum": ["todo", "shopping", "craving", "wishlist", "recipe", "bills"],
            "description": "待办、购物、想吃、愿望、食谱、账单",
        },
        # An array, so that code never has to take a sentence apart. Without 不翻译, Malay was stored as Chinese.
        "things": {"type": "array", "items": {"type": "string"}, "description": "只有 add 才填：东西的名称，从对方的话里照抄，不翻译，一样一项"},
    },
    ["action", "board"],
)
MEMORY = _tool(
    "memory",
    "长期记住家人和家里的事：人的喜好忌口、习惯、东西放在哪里。对方问起这些，先 search。说管家做得好不好的话属于 feedback。",
    {
        "action": {"type": "string", "enum": ["save", "search", "delete", "share"], "description": "save 存；share = 对方要家人也看得到时，分享已经存好的一条"},
        "text": _text("save 是要记的内容，search 是要找什么"),
    },
    ["action"],
)


HISTORY = _tool(
    "history",
    "翻这个聊天以前说过的话。",
    {
        "action": {"type": "string", "enum": ["search"]},
        # Both languages: what was said in one is asked about in another.
        "keywords": {"type": "array", "items": {"type": "string"}, "description": "要找的那件事或东西的关键词，一个词一项：对方的写法，再加中文和英文的说法；只问某段时间聊了什么就不填"},
        "when": _text("对方问的是哪一天或哪段时间说的话，从原话里照抄；没说就不填"),
    },
    ["action"],
)


def _passes_by_name(backend: Any) -> dict[str, dict[str, Any]]:
    """Raju（12-23 15:00） -> the pass. With the real ones to choose from, there is nothing to look up first."""
    listed = backend.execute("visitor_pass_manage", {"action": "list"})
    names: dict[str, dict[str, Any]] = {}
    for one in listed.get("passes") or []:
        label = f"{one['name']}（{datetime.fromisoformat(one['valid_from']):%m-%d %H:%M}）"
        names[label if label not in names else f"{label}{len(names) + 1}"] = one
    return names


def guest_tool(backend: Any) -> dict[str, Any]:
    there = list(_passes_by_name(backend))
    which = {"which": {"type": "string", "enum": [*there, _NO_SUCH], "description": "change、cancel 才填：对方说的是哪一位访客"}} if there else {}
    form = _tool(
        "guest",
        "给门口守卫的访客登记。add 登记新访客，change 改时间、车牌或名字，cancel 取消，look 看登记了谁、几时来、车牌多少。一位访客调用一次。",
        {
            "action": {"type": "string", "enum": ["add", "change", "cancel", "look"] if there else ["add", "look"]},
            **which,
            "name": _text("来的人的名字或称呼，从原话里照抄；对方没说是谁就不填"),
            "car_plate": _text("车牌，从原话里照抄；没有车或没说就不填"),
            "when": _text(_WHEN),
        },
        ["action"],
    )
    if not there:
        return form
    # Not knowing that Raju is a registered visitor, a new time for Raju was taken to the calendar.
    visitors = "、".join(dict.fromkeys(label.partition("（")[0] for label in there))
    return {**form, "intent": f"{INTENTS['guest']}（现在登记着：{visitors}）"}


def _say_visit(one: dict[str, Any], now: datetime) -> dict[str, str]:
    first, last = (datetime.fromisoformat(one[k]).replace(tzinfo=None) for k in ("valid_from", "valid_until"))
    whole = f"{first:%H:%M}" == "00:00" and f"{last:%H:%M}" == "23:59"
    when = say_when(first.date().isoformat(), last.date().isoformat(), now) if whole else say_when(first.isoformat(), last.isoformat(), now)
    return {"name": one["name"], "plate": f"车牌 {one['car_plate']}" if one["car_plate"] else "没有登记车牌", "when": when}


def _pick(tool: dict[str, Any], slots: dict[str, Any]) -> dict[str, Any]:
    """Slots that offer the real entries, as in schedule_manage: which ones are meant is then the model's work.

    They come first: behind a free text slot the model wrote the name there instead of choosing.
    """
    schema = tool["input_schema"]
    properties = {"action": schema["properties"]["action"], **slots, **schema["properties"]}
    return {**tool, "input_schema": {**schema, "properties": properties}}


def _entries(there: list[str], description: str, *more: str) -> dict[str, Any]:
    return {"type": "array", "items": {"type": "string", "enum": [*there, *more]}, "description": description}


def list_tool(backend: Any) -> dict[str, Any]:
    choices = getattr(backend, "list_choices", None)
    there = list(choices(str(backend.current_goal or ""))) if choices else []
    if not there:
        return LISTS
    # As `keep` in the schedule form: asked only which ones, "all but the bread" was answered with the bread.
    slots = {
        "keep": _entries(there, "done、remove 时先看对方有没有说哪几样除外、不算在内，有就选在这里；没说不填"),
        "which": _entries(there, f"done、remove 才填：对方说的那几样；除了 keep 以外全都是就选 {_ALL}；对方说的东西清单上没有就选 {_NO_SUCH}", _ALL, _NO_SUCH),
    }
    return _pick(LISTS, slots)


def memory_tool(backend: Any) -> dict[str, Any]:
    choices = getattr(backend, "memory_choices", None)
    there = list(choices(str(backend.current_goal or ""))) if choices else []
    if not there:
        return MEMORY
    return _pick(MEMORY, {"which": _entries(there, f"delete、share 才填：记着的事里，对方说的那一条；不在里面就选 {_NO_SUCH}", _NO_SUCH)})


def camera_tool(backend: Any) -> dict[str, Any]:
    there = [camera.name for camera in backend.cameras.visible()]
    return _tool(
        "camera",
        "摄像头现在拍一张照片，发给对方看。",
        {"which": _entries(there, f"要看哪几个摄像头；对方说的地方不在里面就选 {_NO_SUCH}", _NO_SUCH)},
        ["which"],
    )


FEEDBACK = _tool("feedback", "对方说管家哪里做错了、没做到、以后要怎么改，或叫你把反馈记下来：原话存下来给主人看。不用参数。", {}, [])
CLOCK = _tool("clock", "现在几点。对方问时间才用。不用参数。", {}, [])
WEATHER = _tool("weather", "查外面天气和天气预报：晴雨、气温冷暖。when 写对方问的哪天或哪个时段，照抄原话；没说就不填。", {"when": _text(_WHEN)}, [])
TELL = _tool(
    "tell",
    "替对方把原话转告给家里另一个人：告诉他一件事、问他一件事、叫他做什么。send 发出去（只能照抄对方刚才的话，不能自己编内容，没说要带什么话就写 没说），look 看之前发过什么，take_back 撤回之前发的一条。",
    {
        # Without look, 你发了什么 was filled in as take_back, the nearest there was. See TELL_JOBS.
        # It stays in front: with to first, 跟他说收到 went to everybody.
        "action": {"type": "string", "enum": ["send", "look", "take_back"]},
        "to": {},  # the people of this home, see tell_tool
        # Copied, not put into its own words: asked to write the message, it added things nobody had said and
        # turned English and Malay into Chinese.
        "words": _text("send 才填：从对方的话里一字不改抄出要转告给那个人听的原话，不翻译、不自己编话；对方没说要讲什么就写 没说"),
    },
    ["action"],
)
# Which of them it is, is asked on its own, as with doing and looking for devices, and the form then has only the slots
# of that job: with all in one form, 帮我跟我妈说一声, where the words are still missing, was filled in as look.
TELL_JOBS = {
    "send": ("要管家现在去跟家里某人说、问他或叫他做什么（还没讲要说什么也算）", ["to", "words"]),
    "look": ("问管家之前替对方带过什么话、发了没有", ["to"]),
    "take_back": ("撤回、收回之前带过的话", ["which"]),
}


def for_one_job(form: dict[str, Any], action: str) -> dict[str, Any]:
    """The form of tell, as the model is sent it, for send, look or take_back alone."""
    function = form["function"]
    slots, needed = function["parameters"]["properties"], TELL_JOBS[action][1]
    properties = {"action": {**slots["action"], "enum": [action]}, **{name: slots[name] for name in needed if name in slots}}
    required = ["action"] if action == "look" else list(properties)
    return {**form, "function": {**function, "parameters": {**function["parameters"], "properties": properties, "required": required}}}


_NOBODY = "不在这里面的人"


_SELF = "对方自己"
_NOT_SAID = "没说"
_EVERYONE = "全家"


def _with_people(tool: dict[str, Any], slot: str, about: dict[str, Any]) -> dict[str, Any]:
    schema = tool["input_schema"]
    return {**tool, "input_schema": {**schema, "properties": {**schema["properties"], slot: about}}}


def _sent_by_name(backend: Any) -> dict[str, dict[str, Any]]:
    """1. 给妈妈的（12-23 10:33） -> the message, the newest first. With the real ones to choose from, there is nothing to look up first.

    Not what they say: with 妈，我刚才… on the form, the next message was written in that manner.
    """
    people, sent = dict(backend.relay.recipients()), {}
    for old in backend.relay.sent_by_caller():
        when = datetime.fromtimestamp(old["created_at"])
        if not old["withdrawn_at"]:
            sent[f"{len(sent) + 1}. 给{people.get(old['recipient'], old['recipient'])}的（{when:%m-%d %H:%M}）"] = old
    return sent


def tell_tool(backend: Any) -> dict[str, Any]:
    names = [name for _, name in backend.relay.recipients()]
    form = TELL
    if backend.visitor is not None:  # the same form as for the family, which the model fills in well
        visitor = _visitor_name(backend.visitor)
        names.append(visitor)
        form = {
            **TELL,
            "description": f"替对方发信息给家里另一个人或{visitor}：告诉他一件事、问他一件事、叫他做一件事。send 发出去，look 看之前发过什么，take_back 撤回之前发的一条。",
            "intent": f"带话给{visitor}或家里人：回他话、告诉他一件事、叫他做什么、问他什么，管家现在就发信息过去；撤回带过的话，或看带过什么话",
        }
    if sent := list(_sent_by_name(backend)):
        form = _with_people(form, "which", {"type": "string", "enum": sent, "description": "take_back 才填：要撤回的是哪一条，最新的在前"})
    else:
        form = _with_people(form, "action", {"type": "string", "enum": ["send", "look"]})
    return _with_people(
        form,
        "to",
        {"type": "array", "items": {"type": "string", "enum": [*names, _NOBODY, _NOT_SAID]}, "description": f"send 才填：发给谁，可以几个人；对方没说要跟谁讲就写 {_NOT_SAID}"},
    )


def where_tool(backend: Any) -> dict[str, Any]:
    names = [name for pid, name in backend.relay.recipients() if pid != FAMILY_GROUP]
    whom = {"type": "array", "items": {"type": "string", "enum": [*names, _SELF, _EVERYONE]}, "description": "要看谁，可以几个人"}
    return _tool("where", "查看家里人现在在哪里、在不在家、到家了没有。只看，不会发信息给他们。", {"who": whom}, ["who"])


def profile_tool(backend: Any) -> dict[str, Any]:
    names = [name for pid, name in backend.relay.recipients() if pid != FAMILY_GROUP]
    items = {"type": "string", "enum": [*names, _SELF, _EVERYONE]}
    whom = {"type": "array", "items": items, "minItems": 1, "description": "谁的资料，可以几个人"}
    return _tool("profile", "打开家里人的个人资料：全名、小名、电话号码、住哪一间、身份。", {"who": whom}, ["who"])


def reminder_tool(backend: Any) -> dict[str, Any]:
    return REMINDER


def _visitor_name(visitor: Any) -> str:
    return f"外人 {visitor.number} 号"


def visitor_tool(backend: Any) -> dict[str, Any]:
    name = _visitor_name(backend.visitor)
    return {
        **_tool(
            "visitor",
            f"{name}的留言以后还要不要转到家庭群：block 不要再转来；unblock 恢复转来。",
            {"action": {"type": "string", "enum": ["block", "unblock"]}},
            ["action"],
        ),
        "intent": f"以后不要再收{name}的留言：拉黑、屏蔽、别理他；或恢复收他的留言",
    }


def schedule_tool(backend: Any) -> dict[str, Any]:
    """The order for a device as in home, and a time. up and down are left out: from what, nobody knows yet."""
    home_props = home_tool(backend)["input_schema"]["properties"]
    examples = backend.person_registry.whose_examples(backend.caller) if backend.person_registry is not None else "我"
    boxes = {k: dict(v) for k, v in home_props.items()}
    boxes["keep"] = {**boxes["keep"], "description": "先看对方有没有说哪几样设备要留着、不要动，有就只填中文名（英文或马来文必须翻译成中文再填），几样用、隔开；没说不填"}
    boxes["room"] = {**boxes["room"], "description": f"哪个房间、楼层或谁的（填中文名，英文或马来文必须翻译成中文再填；中文照抄，几处用、隔开，如 {examples}、全家）；这句话没提任何地方或人，才写 没说（会用对方自己的房间）"}
    boxes["device"] = {**boxes["device"], "description": "什么设备（只填中文名，英文或马来文必须翻译成中文再填）：说其中几样写那几样的中文名，说整类写 灯、冷气、风扇、窗帘、全部；几样用、隔开"}
    boxes["action"] = {"type": "string", "enum": ["on", "off", "set"], "description": "on 打开；off 关掉；set 调到某个数值或模式"}
    head = {k: boxes[k] for k in ("keep", "room", "device", "action") if k in boxes}
    tail = {k: v for k, v in boxes.items() if k not in head}
    return _tool(
        "schedule",
        "由管家定时控制家里的设备，到了时间才自动打开、关掉或调好，现在不动。时间不同或要做的事不同，就分几次调用，每次写一个时间。",
        {**head, "when": _text(_WHEN + "；每天、几次、到哪天为止也照抄"), **tail},
        ["room", "device", "action", "when"],
    )


_ALL = "全部"
SCHEDULE_SAVE = _tool(
    "schedule_save",
    "对方回答了刚才念的定时对不对。",
    {"answer": {"type": "string", "enum": ["对", "不要", "要改"], "description": "对 = 照念的存下来；不要 = 完全不存了；要改 = 不对，要改时间或设备"}},
    ["answer"],
)


def for_one_decision(form: dict[str, Any], answer: str) -> dict[str, Any]:
    """The form of schedule_save, as the model is sent it, when the first step already knows what was answered."""
    function = form["function"]
    slots = function["parameters"]["properties"]
    properties = {**slots, "answer": {**slots["answer"], "enum": [answer]}}
    return {**form, "function": {**function, "parameters": {**function["parameters"], "properties": properties}}}


CHANGE_SAVE = _tool(
    "schedule_save",
    "对方回答了刚才念的要改的设置对不对。",
    {"answer": {"type": "string", "enum": ["对", "不要"], "description": "对 = 照念的改；不要 = 不改了"}},
    ["answer"],
)


_OFF_ALL, _OFF_SOME, _LEAVE, _UNCLEAR = "全部关掉", "只关其中几样", "都不关", "听不出"
# Whether anything is to go off is asked on its own with the question in view, as with TELL_JOBS: filled in from the
# reply alone, with 全部关掉 first and nothing for "cannot tell", two replies meaning "leave them" switched all off.
# The first is taken when the model names none, so it is the one that changes nothing.
_ASKED_ANSWERS = {
    "unclear": ([_UNCLEAR], "没说要不要关：只道谢、叫管家等一下、反过来问，或听不出来"),
    "leave": ([_LEAVE], "什么都不要关，让它们继续开着"),
    "off": ([_OFF_ALL, _OFF_SOME], "好、要、可以：有东西要关掉（全部，或其中几样）"),
}


def for_one_answer(form: dict[str, Any], allowed: list[str], slots_left: list[str]) -> dict[str, Any]:
    """The form for an answer to the butler's own question, as the model is sent it, once it is known what was answered."""
    function = form["function"]
    slots = function["parameters"]["properties"]
    properties = {"answer": {**slots["answer"], "enum": allowed}, **{name: slots[name] for name in slots_left if name in slots}}
    return {**form, "function": {**function, "parameters": {**function["parameters"], "properties": properties, "required": ["answer"]}}}


def asked_tool(backend: Any) -> dict[str, Any]:
    """Offered only when the question about devices left on is being answered."""
    names = [d["name"] for d in backend.asked_devices]
    return {
        **_tool(
            "asked",
            f"对方回答了管家问的话：这些还开着（{'、'.join(names)}），要关掉吗？",
            {
                "answer": {
                    "type": "string",
                    "enum": [_OFF_ALL, _OFF_SOME, _LEAVE, _UNCLEAR],
                    "description": f"{_OFF_ALL} = 要、好；{_OFF_SOME} = 有的关、有的留着",
                },
                "which": {
                    "type": "array",
                    "items": {"type": "string", "enum": names},
                    "description": f"{_OFF_SOME} 才填：要关掉的那几样，要留着的不选",
                },
            },
            ["answer"],
        ),
        "question": f"{'、'.join(names)}还开着，要关掉吗？",  # what the person is answering
        "answers": _ASKED_ANSWERS,
        "which_for": ("off",),
        "instead_of": ("home", "home_look"),  # switching something then means the devices that were asked about
        "intent": f"回答管家刚问的「{'、'.join(names)}还开着，要关掉吗」：要关、不用关，或只关其中几样",
    }


def _schedules_by_name(backend: Any, now: datetime) -> dict[str, str]:
    """每天 23:00：客厅吊灯关闭 -> its number. With the real ones to choose from, there is nothing to look up first."""
    me = backend.person_registry.find_person(backend.caller)
    names = {}
    for row in backend.schedules.mine():
        maker = backend.person_registry.find_person(row["person_id"])
        whose = f"（{maker.title}定的）" if maker and maker.person_id != me.person_id else ""
        names[f"{say_schedule(schedule_of(row), now)}：{row['what']}{whose}"] = row["id"]
    return names


def schedule_manage_tool(backend: Any, now: datetime | None = None) -> dict[str, Any]:
    names = list(_schedules_by_name(backend, now or datetime.now()))
    called = say_nicknames(reachable_devices(backend)) if getattr(backend, "device_store", None) else ""
    choices = [*names, _ALL] if len(names) > 1 else names
    which = {
        "which": {
            "type": "array",
            "items": {"type": "string", "enum": choices},
            "description": f"change_time、pause、resume、cancel 必须选出符合对方说的那一条或几条（对照时间、开或关、什么设备）；只有明确说所有或全部才选 全部；look 不用填。现有：{' / '.join(names)}" + (f"。{called}" if called else ""),
        }
    } if names else {}
    actions = ["look", "change_time", "cancel", "pause", "resume"] if names else ["look"]
    return _tool(
        "schedule_manage",
        "管理已经定好的定时：look 查看，change_time 改时间，cancel 取消或不要再自动开/关，pause 暂停，resume 恢复。",
        {
            "action": {"type": "string", "enum": actions, "description": "look 查看有哪些；change_time 改时间；cancel 取消、删掉、不要再自动开或关了（no longer needed）；pause 仅在明确说「暂停 / pause」且还要保留时选；resume 恢复"},
            **which,
            "when": _text("change_time 才填：对方说的新时间，从原话里一字不差抄下来，不要换算；不是改时间就不填"),
        },
        ["action"],
    )


CANNOT = _tool(
    "cannot",
    "对方要办的事，其他工具都办不到，比如联系外面的人、替对方打电话、叫车、订东西、上网查。",
    {"what": _text("对方要办的事")},
    ["what"],
)

_NEEDS = {
    "notice": ("settings_manage", notice_tool),
    "allow": ("settings_manage", allow_tool),
    "names": ("settings_manage", names_tool),
    "visitor": ("visitor_manage", visitor_tool),
    "asked": ("home_control", asked_tool),
    "consent": ("consent_answer", consent_tool),
    "home": ("home_control", home_tool),
    "home_look": ("home_lookup", home_look_tool),
    "schedule": ("automation_propose", schedule_tool),
    "schedule_manage": ("automation_manage", schedule_manage_tool),
    "tell": ("relay_message", tell_tool),
    "where": ("location_ask", where_tool),
    "profile": ("profile_ask", profile_tool),
    "weather": ("weather_ask", WEATHER),
    "camera": ("camera_ask", camera_tool),
    "calendar": ("calendar_manage", CALENDAR),
    "reminder": ("reminder_manage", reminder_tool),
    "list": ("list_manage", list_tool),
    "memory": ("memory_manage", memory_tool),
    "file": ("vault_find", file_tool),
    "history": ("history_search", HISTORY),
    "guest": ("visitor_pass_manage", guest_tool),
    "feedback": ("feedback_save", FEEDBACK),
}


# What each tool is for in one line, for choosing between them before anything is said.
INTENTS = {
    # "回电话" and "说句话" are needed: without them 叫小芳打给我 went to cannot and 跟阿美说生日快乐 to small talk.
    "tell": "带话给家里人：告诉他一件事或替对方跟他说句话、叫他做什么或回电话、问他什么，管家现在就发信息给那个人或发到家庭群问大家；撤回带过的话，或看带过什么话",
    # Without this line 我妈在哪里 was taken for talk, and ended in a made-up answer or a made-up message to her.
    "where": "看家里人现在在哪里、在不在家、到家了没有、谁在家",
    # Short on purpose: with rain and umbrellas named here, 告诉阿美外面在下雨 was taken for a question about the weather.
    "weather": "问天气预报",
    "home": "操作家里的设备：打开、关掉、调灯、冷气、风扇、窗帘",
    "home_look": "查看家里设备现在的状态、温度",
    "calendar": "日历：问某天或某段日子有什么事、忙不忙、有没有空；或叫管家记进、修改、取消日历日程",
    "reminder": "提醒：到了某个时间才提醒我或家里人；查看、修改、取消提醒",
    # Each word here moves other sentences. Measured on 300 of them: with 记下来 in the line for notes, complaints and
    # messages about where something is went to the notes.
    "list": "清单：购物清单、待办清单——要买什么、哪样买好了或不要了",
    "memory": "记事：家人的喜好、习惯、东西放哪里，也可以忘掉",
    # The archive of personal data has no line of its own: that moved 6 to 12 of 235 other sentences, this moves 2.
    # Which of the two is meant is asked afterwards, see _second_look.
    "file": "文件和资料：证件、单据、报价、说明书、账户，查里面的内容、发送、保存、删除；家里人的全名、电话",
    "feedback": "反馈：说管家哪里做错、没听懂、没做到、要改进，要管家记录下来",
    "history": "翻聊天记录：问别人说过、报过、答应过什么（几时来、多少钱、订了哪里），或这里以前聊过什么",
    "guest": "访客登记，给门口守卫放行：登记要来家里的人；问谁要来、访客车牌；访客改时间或不来了",
    "clock": "问现在几点",
    "visitor": "以后收不收引用的那个外人的留言",  # offered only when such a message is quoted
    "asked": "回答管家问的：还开着的设备要不要关",  # offered only when that question is quoted
    "consent": "回答管家问的：别人要你的私密文件，给不给",  # offered only while such a question waits
    "notice": "通知开关：早报、生日提醒、门铃、电量、洗衣机、出门没关这些自动通知以后要开、要关、要不要在群里通知；问有哪些通知可以开",
    "allow": "权限：准许或不准别人开我房间的设备、看我的位置，可以只准几个小时；改某人在家里的身份；我的位置给不给家里人看",
    "names": "改称呼和叫法：管家以后怎么叫我，我以后把某个设备叫做什么，我住哪一间",
    "camera": "看摄像头现在拍到什么：门口有没有人、院子和客厅的画面",
    # When2Call (https://arxiv.org/abs/2504.18851): being unable to help is an outcome of its own. Without it, 转告阿姨
    # had to be sorted under one of the tools, and the answer then promised what no tool had done.
    "cannot": "要管家自己办但办不到的事：打外线电话给外面的人或商家、联系外人、叫车、订东西、上网查",
}
DROPPED = "不办了：刚才那件事算了、不用了、以后再说（never mind、tak payah）"  # offered only while a job is unfinished
ABILITIES = "问管家是谁、会做什么（who are you, what can you do）"
CHAT = "闲聊、问候、讲自己的事、外面的事；像是在跟别人说话"


def _missing(what: str, ask: str = "") -> dict[str, Any]:
    return {"ok": False, "missing": what, **({"ask": ask} if ask else {})}


# As with a lamp that is off already. Told as a failure, it was tried four times over and 改回三点半 "did not work".
_SAME = {"ok": True, "changed": False, "note": "本来就是这样，什么都没有改。"}


def _failed(result: dict[str, Any]) -> dict[str, Any]:
    return {"ok": False, "error": result.get("error") or "没有办成。"}


def _span(entry: dict[str, Any], start: str, end: str | None = None) -> tuple[datetime, datetime | None]:
    first, last = (datetime.fromisoformat(entry[k]).replace(tzinfo=None) if k and entry.get(k) else None for k in (start, end))
    return first, last


def _iso(moment: datetime, whole_day: bool) -> str:
    return moment.date().isoformat() if whole_day else f"{moment.replace(tzinfo=None).isoformat(timespec='seconds')}+08:00"


def _same_moment(new: str, old: str | None) -> bool:
    return bool(old) and datetime.fromisoformat(new).replace(tzinfo=None) == datetime.fromisoformat(old).replace(tzinfo=None)


def _public_event(event: dict[str, Any], calendar: str, now: datetime) -> dict[str, Any]:
    return {
        "event_id": event["event_id"],
        "title": event["title"],
        "when": say_when(event["start"], event["end"], now),
        "calendar": _CALENDARS[calendar],
    }


def _public_reminder(entry: dict[str, Any], now: datetime, names: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {"when": say_when(entry["next_fire_at"], None, now)}
    if entry.get("repeats"):
        out["repeat"] = entry["repeat_summary"]
    if names:
        out["whom"] = names.get(entry.get("for_id"), _SELF)
    out |= {"reminder_id": entry["reminder_id"], "text": entry["text"]}
    return out


_DRAFTS = "schedule_drafts"  # among a conversation's entries: read back, not agreed to yet
_PENDING_SCHEDULE = "pending_schedule"  # partial schedule waiting for an hour or confirmation


def _as_row(when: Schedule) -> dict[str, Any]:
    return {"first": when.first.isoformat(), "repeat": when.repeat, "last": when.last.isoformat() if when.last else None}


def _repeat_form(repeat: dict[str, Any] | None) -> dict[str, Any]:
    if not repeat:
        return {}
    if repeat["freq"] == "weekly" and repeat.get("days"):
        return {"每逢": [f"星期{_WEEKDAYS[d]}" for d in repeat["days"]]}
    label = _EVERY.get((repeat["freq"], repeat["interval"]))
    return {"重复": label} if label else {}


def _squeezed(words: Any) -> str:
    return "".join(str(words or "").split()).casefold()


def _in_common(words: str, said: str) -> bool:
    """Whether the words share anything with what was said: two Chinese characters in a row, or a word in Latin letters."""
    parts = lambda text: {run[i:i + 2] for run in re.findall("[\u4e00-\u9fff]+", text) for i in range(len(run) - 1)} | set(re.findall("[a-z]{3,}", text.lower()))
    return bool(parts(words) & parts(said))


class ButlerTools:
    """Runs one person's tool calls against the backend (permissions and read-back live there)."""

    several_orders = False  # in the message being answered
    whole = ""  # that message, while only one of its orders is being done and the goal is the words of that one
    earlier = ""  # and what was said before it
    drafts: list[dict[str, Any]] = []  # schedules read back in the answer being given
    shown: set[str] = set()  # calendar entries the model was shown while answering this message

    def __init__(self, backend: Any, now_fn: Callable[[], datetime], times: TimeReader | None = None, fill: Callable[..., dict[str, Any]] | None = None) -> None:
        self.fill = fill
        self._message = ("", "")  # who said what, for the further calls of one message
        self._copied: dict[str, Any] | None = None  # its words, once they were copied out
        self._kept = ""  # what it said to leave alone
        self._on = ""  # what it wanted on
        self._absent = ""  # what it asked for and the home has not
        self.backend = backend
        self.now_fn = now_fn
        self.times = times
        self.drafts: list[dict[str, Any]] = []
        self.say_here = ""  # words for everybody, ordered in the family group itself
        self.shown: set[str] = set()

    def available(self, entries: dict[str, Any] | None = None, last_said: str = "") -> list[dict[str, Any]]:
        """`last_said` is what the butler said last in this conversation."""
        usable = self.backend.available_tools()
        now = (self.now_fn() or datetime.now()).replace(tzinfo=None)
        drafting = bool((entries or {}).get(_DRAFTS))
        tools = []
        for name, (handler, definition) in _NEEDS.items():
            if handler not in usable or (name == "asked" and not self.backend.asked_devices):
                continue
            if name == "camera" and not (getattr(self.backend, "cameras", None) and self.backend.cameras.visible()):
                continue
            if name == "consent":
                asked_again = any(m["tool"] == "consent" and m["fresh"] for m in (entries or {}).get("open", []))
                if self.backend.chat_type != "dm" or not self.backend.consent.heard(last_said, asked_again):
                    continue
            if name == "schedule_manage":
                if drafting and not _schedules_by_name(self.backend, now):
                    continue
                tools.append(schedule_manage_tool(self.backend, now))
            else:
                tools.append(definition(self.backend) if callable(definition) else definition)
        save = CHANGE_SAVE if drafting and "change" in entries[_DRAFTS][0] else SCHEDULE_SAVE
        return tools + ([save] if drafting else []) + [CLOCK, CANNOT]

    def run(self, name: str, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """`entries` remembers this conversation's calendar and reminder entries by id."""
        people = self.backend.person_registry
        unknown: list[str] = []
        # What the family shares names people by their real names; a person's own diary keeps their own words.
        if people is not None and (name in ("file", "list", "memory", "home", "home_look", "schedule") or args.get("family")):
            args = dict(args)
            if args.get("whose"):  # one of the choices offered, only looked up
                choices = people.whose_choices(self.backend.caller)
                args["whose"] = choices.get(args["whose"], args["whose"])
            for key in ("whose", "file", "title", "notes", "text", "room", "device"):
                if isinstance(args.get(key), str):
                    args[key], missing = people.real_names(self.backend.caller, args[key])
                    unknown += missing
            if name == "file" and args.get("whose") and people.person_named_in(args["whose"]) is None:
                heard = people.person_sounding_like(args["whose"])
                args["whose"] = heard.canonical_name if heard else args["whose"]
        result = getattr(self, f"_{name}")(args, entries)
        if unknown and name in ("file", "home", "home_look", "schedule"):
            result["unknown_person"] = f"{self.backend.caller}说的「{'、'.join(dict.fromkeys(unknown))}」是哪一位，不确定"
        return result

    def _time(
        self, kind: str, args: dict[str, Any], now: datetime, old: tuple[datetime, datetime | None] | None = None
    ) -> SpokenTime | None:
        """The time one order is for.

        The whole message is read, as setiap hari and lusa were often left out of the copied words. The copied words
        are read when they are the better source: the message has several orders, or the time was said earlier on.
        """
        when, order = _squeezed(args.get("when")), str(self.backend.current_goal or "")
        # For 提醒我交水费, the first of two orders, 明天 was put in, which nobody had said.
        if self.whole and when and when not in _squeezed(self.whole) and self.times.read(kind, order, now, old) is None:
            return None
        for words in filter(None, self._words_about_time(args, old is not None)):
            if found := self.times.read(kind, words, now, old):
                return found
        return None

    def _words_about_time(self, args: dict[str, Any], moving: bool, copied_first: bool = False) -> tuple[str, str]:
        message = str(self.backend.current_goal or "")
        when, length = (str(args.get(slot) or "").strip() for slot in ("when", "how_long"))
        length = {"later": "推迟", "earlier": "提前"}.get(args.get("action"), "") + length if length else ""
        copied = "，".join(words for words in (when, length) if words)
        if self.whole:
            if not copied:
                return message, ""
            # 他来之前半小时提醒我 leans on the 明天下午三点 of another order, and that alone was put in the form. A time that
            # stands nowhere in the message was worked out already: 前一天晚上八点 as 下个星期五晚上八点.
            leans = _squeezed(when) in _squeezed(self.whole) and _squeezed(when) not in _squeezed(message)
            return (f"{copied}，{message}", copied) if leans else (copied, message)
        here = _squeezed(when) in _squeezed(message)
        # 每天 23:30 was put in for 把十一点的定时改到十点半: a new hour that stands nowhere in the message was worked out, wrongly.
        prefer_copied = bool(copied) and (copied_first or (self.several_orders and (here or not moving)) or (not moving and not here))
        return (copied, message) if prefer_copied else (message, copied)

    def _calendar(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        verb, now = args.get("action"), self.now_fn().replace(tzinfo=None)
        if verb == "look":
            return self._look_at_calendars(args, entries, now)

        old = entries.get(str(args.get("event_id") or ""))
        if old is not None and "calendar" not in old:  # the number of a reminder
            old = None
        if verb == "cancel" and old is not None and old.get("cancelled"):
            return self._already_gone(old)
        if verb != "add" and (old is None or bool(old.get("cancelled")) != (verb == "restore")):
            return self._offer_events(verb, args, entries, now)
        if verb == "cancel" and args["event_id"] not in self.shown and self._time("look", args, now) is not None:
            # 移除今天全部的安排 took away only the one entry the conversation knew of, so a day is looked at first.
            offered = self._offer_events(verb, args, entries, now)
            if len(offered.get("events") or []) > 1:
                return offered
        call: dict[str, Any] = {
            "action": {"add": "create", "cancel": "delete", "restore": "restore"}.get(verb, "update"),
            "calendar": old["calendar"] if old else ("family" if args.get("family") else "personal"),
        }
        if old:
            call["event_id"] = args["event_id"]
        if verb in ("add", "change") and args.get("title"):
            call["title"] = args["title"]
        if verb in ("add", "later", "earlier") or (verb == "change" and (args.get("when") or args.get("how_long"))):
            times = self._event_times(self._time("calendar", args, now, _span(old, "start", "end") if old else None), old)
            if "start" not in times:
                return _missing("推多久") if verb in ("later", "earlier") else times
            call.update(times)

        if verb in ("change", "later", "earlier"):
            same_time = "start" not in call or all(_same_moment(call[k], old[k]) for k in ("start", "end"))
            if same_time and call.get("title") in (None, old.get("title")):
                return _SAME
        result = self.backend.execute("calendar_manage", call)
        if verb == "cancel" and old is not None and result.get("status") == "not_found":
            return self._already_gone(old)
        if not result.get("ok"):
            return _failed(result)
        event = {**result["event"], "event_id": result["event_id"]}
        self._remember_event(entries, event, call["calendar"], cancelled=verb == "cancel")
        return {
            "ok": True,
            "did": verb,
            "event": _public_event(event, call["calendar"], now),
        }

    @staticmethod
    def _event_times(spoken: SpokenTime | None, old: dict[str, Any] | None) -> dict[str, Any]:
        if spoken is None:
            return _missing("是哪一天、几点")
        start, end = spoken.start, spoken.end
        whole = spoken.whole_days
        if old and "T" not in old["start"]:
            old_start, old_end = _span(old, "start", "end")
            if end - start == old_end - old_start:  # no new length was named: it stays whole days, or needs an end
                whole, end = start.time() == old_start.time(), end if start.time() == old_start.time() else None
        if whole:
            return {"all_day": True, "start": _iso(start, True), "end": _iso(end or start, True)}
        if end is None:
            return _missing("到几点结束，或者多久")
        return {"all_day": False, "start": _iso(start, False), "end": _iso(end, False)}

    @staticmethod
    def _already_gone(old: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "changed": False, "event": f"「{old['title']}」之前就取消了，日历里已经没有"}

    def _offer_events(self, verb: str, args: dict[str, Any], entries: dict[str, dict[str, Any]], now: datetime) -> dict[str, Any]:
        """The real entries to choose from, for an order that named none of them."""
        if verb == "restore":
            events: Any = []
            for calendar in _CALENDARS:
                deleted = self.backend.execute("calendar_manage", {"action": "list", "calendar": calendar}).get("deleted") or []
                for event in deleted[:3]:  # the newest come first
                    self._remember_event(entries, event, calendar, cancelled=True)
                    events.append(_public_event(event, calendar, now))
        else:
            # In a change the time that was said is the new one, so it says nothing about where the entry is now.
            seen = self._look_at_calendars(args, entries, now, anywhere=verb != "cancel")
            if not seen["ok"]:
                return seen
            events = seen["events"]
        if not events or isinstance(events, str):
            return {"ok": False, "error": "没有取消过的日程可以恢复。" if verb == "restore" else "这段时间本来就没有日程，什么都没有改。"}
        return {"ok": False, "error": f"还没有改。从 events 里选对方说的那些，用它的 event_id 再调用一次 {verb}，一条一次。", "events": events}

    def _look_at_calendars(
        self, args: dict[str, Any], entries: dict[str, dict[str, Any]], now: datetime, anywhere: bool = False
    ) -> dict[str, Any]:
        span = None if anywhere else self._time("look", args, now)
        limits: dict[str, Any] = {}
        if span:
            limits = {"range_start": span.start.date().isoformat(), "range_end": (span.end or span.start).date().isoformat()}
        found: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for calendar in _CALENDARS:
            result = self.backend.execute("calendar_manage", {"action": "list", "calendar": calendar, **limits})
            if not result.get("ok"):
                errors.append(result)
                continue
            for event in result.get("events") or []:
                self._remember_event(entries, event, calendar)
                self.shown.add(event["event_id"])
                found.append((event["start"], _public_event(event, calendar, now)))
            # Only remembered: shown beside 没有日程, the cancelled ones were read out as plans for today.
            for event in result.get("deleted") or []:
                self._remember_event(entries, event, calendar, cancelled=True)
        if len(errors) == len(_CALENDARS):
            return _failed(errors[0])
        found.sort(key=lambda pair: pair[0])
        out: dict[str, Any] = {"ok": True, "events": [entry for _, entry in found] or "没有日程"}
        if span:
            first, last = span.start, span.end or span.start
            out["period"] = f"{first:%m月%d日}" + (f" 到 {last:%m月%d日}" if last.date() != first.date() else "")
        return out

    @staticmethod
    def _remember_event(entries: dict[str, dict[str, Any]], event: dict[str, Any], calendar: str, cancelled: bool = False) -> None:
        entries[event["event_id"]] = {"calendar": calendar, **{k: event[k] for k in ("title", "start", "end")}, "cancelled": cancelled}

    def _reminder(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        verb, now = args.get("action"), self.now_fn().replace(tzinfo=None)
        names = dict(self.backend.relay.recipients()) if self.backend.relay is not None else {}
        if verb == "look":
            result = self.backend.execute("reminder_manage", {"action": "list"})
            if not result.get("ok"):
                return _failed(result)
            for entry in result["reminders"]:
                self._remember_reminder(entries, entry)
            return {
                "ok": True,
                "reminders": [_public_reminder(entry, now, names) for entry in result["reminders"]] or "没有提醒",
            }

        call: dict[str, Any] = {
            "action": {"add": "create", "cancel": "cancel", "restore": "restore"}.get(verb, "update")
        }
        whom = args.get("whom")
        if verb == "add" and whom is None and names and self.times is not None:
            whom = self._reminder_whom(args, entries, names)
        entries.pop("_pending_reminder_whom", None)
        if verb == "add" and whom not in (None, "", _SELF, "自己"):
            call["for_id"] = next((pid for pid, name in names.items() if name == whom), None)
            if call["for_id"] is None:
                return {"ok": False, "error": "管家只能提醒家里的人，没有存。"}
        old = entries.get(str(args.get("reminder_id") or ""))
        if verb != "add":
            if not args.get("reminder_id"):
                return {"ok": False, "error": "没有写是哪条提醒，先用 look 找到它。"}
            call["reminder_id"] = args["reminder_id"]
        if verb in ("add", "change"):
            if args.get("text"):
                call["text"] = args["text"]
        if verb in ("add", "later", "earlier") or (verb == "change" and (args.get("when") or args.get("how_long"))):
            if verb != "add" and not (old and old.get("at")):
                return {"ok": False, "error": "没有这个编号的提醒，先用 look 找到它。"}
            spoken = self._time("reminder", args, now, _span(old, "at") if old else None)
            caller = self.backend.caller
            who = caller if whom in (None, "", _SELF, "自己") else str(whom)
            if spoken is None:
                if verb == "add" and whom is not None:
                    entries["_pending_reminder_whom"] = (whom, str(args.get("text") or ""))
                if verb in ("later", "earlier"):
                    return _missing("推多久", f"没有存，还不知道要推迟或提前多久。问{caller}多久。")
                return _missing("时间", f"没有存，还不知道要几点提醒{who}。问{caller}几点。")
            if spoken.whole_days:
                if verb == "add" and whom is not None:
                    entries["_pending_reminder_whom"] = (whom, str(args.get("text") or ""))
                # The day is said back: the answer has only an hour, and is then put beside this day.
                day = f"{spoken.start.year}年{spoken.start.month}月{spoken.start.day}日"
                return _missing("几点提醒", f"没有存，知道是{day}，还不知道{day}几点提醒{who}。问{caller}{day}几点。")
            if spoken.start <= now:
                if verb == "add" and whom is not None:
                    entries["_pending_reminder_whom"] = (whom, str(args.get("text") or ""))
                return _missing("将来的时间", f"没有存，{who}的提醒要一个将来的时间。问{caller}几点。")
            call["at"] = _iso(spoken.start, False)
            if spoken.repeat or (old and old.get("repeat")):
                call["repeat"] = spoken.repeat or old["repeat"]
        if verb in ("change", "later", "earlier") and old:
            same_time = "at" not in call or (_same_moment(call["at"], old["at"]) and call.get("repeat") in (None, old.get("repeat")))
            if same_time and call.get("text") in (None, old.get("text")):
                return _SAME
        result = self.backend.execute("reminder_manage", call)
        if not result.get("ok"):
            current = self._reminder({"action": "look"}, entries).get("reminders") if verb != "add" else None
            return {**_failed(result), **({"current_reminders": current} if current else {})}
        entry = {**result["reminder"], "reminder_id": result["reminder_id"]}
        self._remember_reminder(entries, entry)
        shown = _public_reminder(entry, now, names)
        return {"ok": True, "when": shown["when"], "did": verb, "reminder": shown}

    def _reminder_whom(self, args: dict[str, Any], entries: dict[str, Any], names: dict[str, str]) -> str:
        """Ask the model only what the action is and who does it, so a name inside the task is not mistaken for the recipient."""
        pending = entries.get("_pending_reminder_whom")
        if pending:
            saved_whom, saved_text = pending
            if not args.get("text") or args.get("text") == saved_text:
                return str(saved_whom)
        sentence = str(self.backend.current_goal or args.get("text") or "")
        if not sentence:
            return "自己"
        form = {
            "type": "object",
            "properties": {
                "事": {"type": "string"},
                "谁": {"type": "string", "enum": ["自己", *names.values(), _NOBODY]},
            },
            "required": ["事", "谁"],
            "additionalProperties": False,
        }
        system = "先写要提醒去做的那件事（不要把谁写进去），再选到时候提醒谁去做（自己还是别人）。"
        # Shown neither the family nor its own kind of examples, it did not know who a nickname means: 13 of 20, now 19.
        people = [name for pid, name in names.items() if pid != FAMILY_GROUP]
        system += f"\n家里人：{'、'.join(people)}。"
        first, last = people[0], people[-1]
        said_first, said_last = (name.partition("（")[0] for name in (first, last))
        answered = self.times._fill(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": f"提醒我给{said_first}泡茶"},
                {"role": "assistant", "content": json.dumps({"事": f"给{said_first}泡茶", "谁": "自己"}, ensure_ascii=False)},
                {"role": "user", "content": f"明天叫{said_last}关门"},
                {"role": "assistant", "content": json.dumps({"事": "关门", "谁": last}, ensure_ascii=False)},
                {"role": "user", "content": f"ingatkan {said_first} kunci pintu"},
                {"role": "assistant", "content": json.dumps({"事": "kunci pintu", "谁": first}, ensure_ascii=False)},
                {"role": "user", "content": sentence},
            ],
            form,
        )
        return str(answered.get("谁") or "自己")

    @staticmethod
    def _remember_reminder(entries: dict[str, dict[str, Any]], entry: dict[str, Any]) -> None:
        repeat = entry.get("repeat") or {}
        entries[entry["reminder_id"]] = {
            "at": entry["next_fire_at"],
            "text": entry["text"],
            "repeat": {k: repeat.get(k) for k in ("freq", "interval")} if entry.get("repeats") else None,
        }

    def _list(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        verb = args.get("action")
        if verb in ("done", "remove"):
            return self._tick_off(args)
        call = {"board": args.get("board"), "action": "list" if verb == "look" else verb}
        if verb == "add":
            things = args.get("things") or []
            things = things if isinstance(things, list) else [things]
            people = self.backend.person_registry
            if people is not None:  # the list is shared, see run()
                things = [people.real_names(self.backend.caller, str(thing))[0] for thing in things]
            if not things:
                return _missing("要加什么")
            call["text"] = things
        result = self.backend.execute("list_manage", call)
        if not result.get("ok"):
            return _failed(result)
        things = [item["text"] for item in result.get("items") or result.get("added") or []]
        if verb == "look":
            return {"ok": True, "list": result.get("board_label"), "things": things or "空的"}
        return {"ok": True, "did": verb, "list": result.get("board_label"), "things": things}

    def _tick_off(self, args: dict[str, Any]) -> dict[str, Any]:
        """The list handles one thing at a time."""
        there = self.backend.list_choices("")  # all of them, so that 全部 is all of a long list too
        which, keep, named = (args.get(slot) or [] for slot in ("which", "keep", "things"))
        if _ALL in which or (keep and not which):
            which = [label for label, entry in there.items() if entry[0] == args.get("board")]
        chosen = [there[label] for label in dict.fromkeys(which) if label in there and label not in keep]
        unknown: list[str] = []
        if not which:  # it wrote names instead of choosing; only an entry's own name counts
            for name in dict.fromkeys(map(str, named)):
                same = next((entry for entry in there.values() if entry[2].casefold() == name.strip().casefold()), None)
                chosen += [same] if same else []
                unknown += [] if same else [name]
        if not chosen:
            if not which and not unknown:
                return _missing("是哪一样东西")
            # Told only that nothing was changed, the model went on to add the thing.
            left = "、".join(entry[2] for entry in there.values()) or "空的"
            return {"ok": False, "error": f"{'、'.join(unknown) or '对方说的东西'}本来就不在清单上，没有可改的，这件事到此为止。清单上现在是：{left}。"}
        out: dict[str, Any] = {"ok": not unknown, "did": args["action"]}
        if unknown:
            out["not_done"] = [f"{name}：清单上没有" for name in unknown]
        for board, item_id, text in chosen:
            result = self.backend.execute("list_manage", {"action": args["action"], "board": board, "item_id": item_id})
            if result.get("ok"):
                out["list"] = result["board_label"]
                out.setdefault("things", []).append(text)
            else:
                out["ok"] = False  # with ok: true the model overlooked what was not done
                out.setdefault("not_done", []).append(f"{text}：{_failed(result)['error']}")
        return out

    def _memory(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        verb = args.get("action")
        if verb == "save":
            if not args.get("text"):
                return _missing("要记什么")
            # Everyone in the family group has already read it there.
            visibility = "family" if self.backend.chat_type == "group" else "private"
            calls = [{"action": "save", "text": args["text"], "visibility": visibility}]
        elif verb == "search":
            calls = [{"action": "search", "query": args.get("text") or self.backend.current_goal}]
        else:
            there = self.backend.memory_choices("")
            chosen = [there[text] for text in dict.fromkeys(args.get("which") or []) if text in there]
            if not chosen:
                if not args.get("which"):
                    return _missing("是哪一条")
                return {"ok": False, "error": "没有记着对方说的这件事，什么都没有改。"}
            change = {"action": "update", "visibility": "family"} if verb == "share" else {"action": verb}
            calls = [{**change, "memory_id": memory_id} for memory_id in chosen]
        done = []
        for call in calls:
            result = self.backend.execute("memory_manage", call)
            if not result.get("ok"):
                return _failed(result)
            if verb == "search":
                found = [entry["text"] for entry in result["memories"]]
                # Given only what matched, the model made up an answer and saved it.
                return {"ok": True, "found": found or "没有找到", "note": "记着的事都在这里；里面没有写的，就是不知道"}
            done.append(result["memory"])
        return {"ok": True, "did": verb, "memory": "；".join(m["text"] for m in done), "who_can_see": done[-1]["visibility_label"]}

    def _file(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        if args.get("which") and args.get("whose") == self.backend.caller:
            # "Mine" and another's 护照 picked together or instead: what was meant is one's own paper of that kind, and
            # nobody is asked for theirs.
            docs = self.backend.file_choices("")
            kind = {n: d["label"].removeprefix(f"{d['owner']}的") for n, d in docs.items()}
            other = {n for n, d in docs.items() if d["visibility"] == "private" and d["owner"] != self.backend.caller}
            own = [n for n in docs if n not in other and docs[n]["owner"] == self.backend.caller]
            which = [m for n in args["which"] for m in ([o for o in own if kind[o] == kind[n]] if n in other else [n])]
            args = {**args, "which": list(dict.fromkeys(which))}
        result = run_file_tool(self.backend, args, entries)
        # The form's word for one's own is 我. Told a file was 小芳's, 小芳's next call said it was 别的人's.
        for doc in (d for k in ("files", "candidates", "file") for d in (result.get(k) if isinstance(result.get(k), list) else [result.get(k)])):
            if getattr(self.backend, "consent", None) and isinstance(doc, dict) and doc.get("whose") == f"{self.backend.caller}，就是对方自己":
                doc["whose"] = f"我（{self.backend.caller}）"
        consent = getattr(self.backend, "consent", None)
        note = consent.take_note() if consent else ""
        return {"ok": False, "waiting": note} if note else result

    def _history(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        now = self.now_fn().replace(tzinfo=None)
        limits: dict[str, str] = {}
        if args.get("when") and (span := self._time("look", args, now)):
            first, last = span.start, span.end or span.start
            if first > now:  # it was said already, so 星期五 is the one that has been, not the next one
                back = timedelta(days=7 if first - now < timedelta(days=7) else 365)
                first, last = first - back, last - back
            limits = {"after": first.date().isoformat(), "before": last.date().isoformat()}
        words = args.get("keywords") or []
        query = " ".join(map(str, words if isinstance(words, list) else [words]))
        result = self.backend.execute("history_search", {"query": query, **limits})
        if result.get("ok") and not result["matches"] and limits and query:  # all that was said then
            result = self.backend.execute("history_search", {**limits, "limit": 10})
        if not result.get("ok"):
            return _failed(result)
        # One sentence each: with who, time and words in separate fields, the wrong person was named.
        found = [
            f"{m['sender']}在 {datetime.fromisoformat(m['ts']):%m-%d %H:%M} 说「{m['body']}」"
            for m in sorted(result["matches"], key=lambda m: m["ts"], reverse=True)
        ]
        return {"ok": True, "found": "；".join(found) or "没有找到", "note": "只有这个聊天里的话；里面没有的，就是这里没聊过"}

    def _guest(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        verb, now = args.get("action"), self.now_fn().replace(tzinfo=None)
        if verb == "look":
            result = self.backend.execute("visitor_pass_manage", {"action": "list"})
            if not result.get("ok"):
                return _failed(result)
            return {"ok": True, "visitors": [_say_visit(one, now) for one in result["passes"]] or "没有登记的访客"}
        name = str(args.get("name") or "").strip()
        plate = str(args.get("car_plate") or "").strip()
        plate = plate if any(c.isdigit() for c in plate) else ""  # 没有车 is not a plate
        call: dict[str, Any] = {"action": "issue" if verb == "add" else "revoke" if verb == "cancel" else "change"}
        old = None
        if verb != "add":
            old = _passes_by_name(self.backend).get(str(args.get("which") or ""))
            if old is None:
                return _missing("是哪一位访客")
            call["pass_id"] = old["pass_id"]
        if verb != "cancel":
            if name and (old is None or name != old["name"]):
                call["name"] = name
            if plate and (old is None or "".join(plate.split()).upper() != "".join(old["car_plate"].split())):
                call["car_plate"] = plate
            if old is None or args.get("when") or len(call) == 2:
                before = _span(old, "valid_from", "valid_until") if old else None
                spoken = self._time("calendar", args, now, before)
                if spoken is None:
                    lacking = [] if old or name else ["访客叫什么"]
                    return _missing("、".join([*lacking, "哪一天来" if old is None else "改成什么"]))
                first, last = spoken.start, spoken.end
                whole_end = (last or first).replace(hour=23, minute=59, second=0)
                call["valid_from"] = _iso(first.replace(hour=0, minute=0) if spoken.whole_days else first, False)
                call["valid_until"] = _iso(whole_end if spoken.whole_days or last is None else last, False)
            if old is None and not name:
                return _missing("访客叫什么")
        result = self.backend.execute("visitor_pass_manage", call)
        if not result.get("ok"):
            return _failed(result)
        return {"ok": True, "did": verb, "visitor": _say_visit(result["pass"], now)}

    def _feedback(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        result = self.backend.execute("feedback_save", {})
        me = self.backend.person_registry.find_person(self.backend.caller) if self.backend.person_registry else None
        did = "原话已存下" if me is not None and me.role == "owner" else "原话已存下，主人会看到"
        return {"ok": True, "did": did, "saved": result.get("saved_verbatim")} if result.get("ok") else _failed(result)

    def _home(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        joined = self._joined(args)
        result = run_home(self.backend, joined)
        looked = "devices" in result and args.get("action") != "look"
        if looked or joined.get("part") != args.get("part"):  # 冷气开强力 came with 16 degrees, not set and told as set
            place = {key: args[key] for key in ("room", "device") if key in args}
            result["carried_out"] = place | ({"action": "look"} if looked else {"part": joined.get("part"), "action": joined["action"]})
        wrote, meant = ({w.strip() for w in str(a.get("device") or "").split("、") if w.strip()} for a in (args, joined))
        if (wrong := wrote - meant) and not any(w in m for w in wrong for m in meant) and all(any(w in str(d["name"]) for d in reachable_devices(self.backend)) for w in wrong):
            # The model sees the form it wrote, and told the person that this lamp was on.
            result = {**result, "not_touched": f"{'、'.join(sorted(wrong))}没有动，对方说的是{'、'.join(sorted(meant))}"}
        return result

    def _joined(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.fill is None:
            return args
        said = str(self.backend.current_goal or "")
        args = dark_is_off(args) if "0" in said else args  # 调到最暗 came as 0 as well
        if self._message != (message := (str(self.backend.caller or ""), said)):
            self._message, self._copied, self._kept, self._on, self._absent = message, None, "", "", ""
        # 留床头灯就好，别的灯都关 came as two orders, and only the first one knew what to leave alone.
        self._kept = str(args.get("keep") or "") or self._kept
        # 只留灯带，其他的灯关掉 came as 灯带 on and 灯 off: the wider order does not undo the other one.
        wider = is_kind(str(args.get("device") or "")) or str(args.get("device")).count("、") > self._on.count("、")
        kept = self._kept or (self._on if wider else "")
        if kept and args.get("action") == "off":
            args = {**args, "keep": kept}

        def copied() -> dict[str, Any]:
            if self._copied is None:
                self._copied = copy_out(self.backend, self.fill, said)
            return self._copied

        joined = join(self.backend, self.fill, said, copied, whole_or_own(self.fill, said, as_ordered(self.backend, self.fill, said, args)), self._absent)
        joined = device_order(self.backend, self.fill, said, joined)
        self._absent = str(joined.get("absent") or self._absent)
        if args.get("action") == "on" and joined.get("device") and not is_kind(str(joined["device"])):
            self._on = "、".join(filter(None, (self._on, str(joined["device"]))))
        return joined

    def _schedule(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Nothing is kept yet: it runs when nobody is looking, so the person hears first what was understood."""
        now = (self.now_fn() or datetime.now()).replace(tzinfo=None)
        pending = entries.get(_PENDING_SCHEDULE) if not self.drafts else None
        if not self.drafts:
            entries.pop(_DRAFTS, None)
        if pending and args.get("device") in (None, "", "没说"):
            args = {**pending["args"], **{k: v for k, v in args.items() if v not in (None, "", "没说")}}
        elif self.fill is not None:
            said = str(self.backend.current_goal or "").replace(str(args.get("when") or "") or "\0", "")  # beside the hour, 开睡眠模式 was read as off
            args = device_order(self.backend, self.fill, said, args, later=True)
        planned = plan_home(self.backend, args)
        if not planned.get("ok"):
            if not self.drafts:
                form = self._read_schedule_form(args, entries)[0]
                old = entries.get(_PENDING_SCHEDULE) or {}
                merged_form = {**(old.get("form") or {}), **form}
                if "几点" in (old.get("form") or {}) and str(args.get("when") or "").strip() == str((old.get("args") or {}).get("when") or "").strip():
                    merged_form["几点"] = old["form"]["几点"]
                entries[_PENDING_SCHEDULE] = {"args": args, "form": merged_form or old.get("form") or {}}
            return planned
        allowed = self.backend.schedules.check(planned["targets"])
        if not allowed.get("ok"):
            return _failed(allowed)
        form, when = self._read_schedule_form(args, entries)
        if when is None:
            entries[_PENDING_SCHEDULE] = {
                "args": args,
                "form": {
                    k: v
                    for k, v in form.items()
                    if k not in ("几点", "过多久以后") and not (k == "做几次" and v == 1 and ("重复" in form or "每逢" in form))
                },
            }
            return _missing("几点做，要一个将来的时间")
        row = _as_row(when)
        dup = any(
            d["targets"] == planned["targets"]
            and (d["first"], d["repeat"], d["last"]) == (row["first"], row["repeat"], row["last"])
            for d in self.drafts
        )
        if not dup:
            self.drafts.append({"what": planned["what"], "targets": planned["targets"], "form": form, **row})
        entries[_DRAFTS] = self.drafts
        if len(self.drafts) == 1:
            entries[_PENDING_SCHEDULE] = {
                "args": args,
                "form": {k: v for k, v in form.items() if k not in ("几点", "过多久以后")},
                "first": when.first.isoformat(),
            }
        else:
            entries.pop(_PENDING_SCHEDULE, None)
        return {"read_back": "；".join(f"{say_schedule(schedule_of(d), now)}：{d['what']}" for d in self.drafts)}

    def _read_schedule_form(self, args: dict[str, Any], entries: dict[str, Any]) -> tuple[dict[str, Any], Schedule | None]:
        now = (self.now_fn() or datetime.now()).replace(tzinfo=None)
        pending = entries.get(_PENDING_SCHEDULE) if not self.drafts else None
        if not self.drafts:
            entries.pop(_DRAFTS, None)
        base_form: dict[str, Any] = {}
        old_first: datetime | None = None
        if self.drafts:
            base_form = {k: v for k, v in self.drafts[0].get("form", {}).items() if k in ("重复", "每逢")}
        elif pending:
            base_form = dict(pending.get("form") or {})
            if pending.get("first"):
                old_first = datetime.fromisoformat(pending["first"])
            elif str(args.get("when") or "").strip() == str((pending.get("args") or {}).get("when") or "").strip():
                if sched := on_schedule(dict(base_form), now):
                    return base_form, sched
        for words in self._words_about_time(args, bool(pending), copied_first=bool(self.several_orders or self.drafts)):
            if words in ("", "没说"):
                continue
            form = self.times.schedule_form(words)
            if not form:
                continue
            if base_form and "几点" in form and not any(k in form for k in ("哪天", "过多久以后", "重复", "每逢", "做几次", "做到哪天")):
                merged = {**base_form, **form}
                if sched := on_schedule(dict(merged), now, old_first=old_first):
                    return merged, sched
            if self.several_orders and not self.drafts and "几点" in form and not any(k in form for k in ("哪天", "过多久以后", "重复", "每逢", "做几次", "做到哪天")):
                msg_form = self.times.schedule_form(str(self.backend.current_goal or ""))
                shared = {k: msg_form[k] for k in ("重复", "每逢") if k in msg_form}
                if shared:
                    merged = {**shared, **form}
                    if sched := on_schedule(dict(merged), now):
                        return merged, sched
            if sched := on_schedule(dict(form), now):
                return form, sched
        if pending and pending.get("first") and args.get("when") in (None, "", "没说"):
            return dict(pending.get("form") or {}), Schedule(datetime.fromisoformat(pending["first"]), None, None)
        return self.times.schedule_form(str(self.backend.current_goal or "")), None

    def _schedule_time_for_move(self, args: dict[str, Any], now: datetime, old: Schedule) -> Schedule | None:
        message = str(self.backend.current_goal or "")
        when = str(args.get("when") or "").strip()
        here = bool(when) and "".join(when.split()).casefold() in "".join(message.split()).casefold()
        for words in self._words_about_time(args, True, copied_first=here):
            if not words:
                continue
            form = self.times.schedule_form(words, moving=(words == message))
            if not form:
                continue
            if form.keys() & {"推迟", "提前"}:
                spoken = on_the_calendar(dict(form), now, (old.first, None))
                if spoken and spoken.start > now:
                    return Schedule(spoken.start, old.repeat, old.last)
                continue
            if "几点" in form and not any(k in form for k in ("哪天", "过多久以后", "重复", "每逢", "做几次", "做到哪天")):
                merged = {**_repeat_form(old.repeat), **form}
                if sched := on_schedule(dict(merged), now, old_first=old.first):
                    return sched
            if sched := on_schedule(dict(form), now, old_first=old.first if "哪天" not in form and "过多久以后" not in form else None):
                return sched
        return None

    def _schedule_save(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        if args.get("answer") == "要改":
            return {"ok": False, "did": "刚才念的定时还留着，请用 schedule 把新时间或新设备改上去。"}
        drafts = entries.pop(_DRAFTS, [])
        self.drafts = []
        entries.pop(_PENDING_SCHEDULE, None)
        if drafts and "change" in drafts[0]:
            if args.get("answer") != "对":
                return {"ok": True, "did": "没有改", "answered": "好的，没有改。"}
            change = drafts[0]["change"]
            result = self.backend.execute("access_manage" if change["action"] == "set_role" else "settings_manage", change)
            return {**result, "answered": f"已经改好了：{result['did']}"} if result.get("ok") else _failed(result)
        if args.get("answer") != "对":
            return {"ok": True, "did": "没有存，这个定时不要了"}
        now, saved, errors = self.now_fn().replace(tzinfo=None), [], []
        for draft in drafts:
            result = self.backend.execute("automation_propose", draft)
            name = f"{say_schedule(schedule_of(draft), now)}：{draft['what']}"
            saved += [name] if result.get("ok") else []
            errors += [] if result.get("ok") else [f"{name}（{_failed(result)['error']}）"]
        return {"ok": not errors, **({"saved": saved} if saved else {}), **({"error": f"没有存成：{'；'.join(errors)}"} if errors else {})}

    def _notice(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        return run_notice(self.backend, args)

    def _names(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        return run_names(self.backend, self.fill, args)

    def _allow(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        result = run_allow(self.backend, args)
        if "change" not in result:
            return result
        change, text = result["change"], result["read_back"]
        if change["action"] == "room" and change["on"] and self.times is not None:
            now = self.now_fn()
            if end := lent_until(self.times, str(self.backend.current_goal or ""), now):
                if end <= now:
                    return {"ok": False, "error": "说的时间已经过了，没有改。"}
                change = {**change, "until": end.isoformat()}
                text += f"，到{say_when(end.replace(tzinfo=None).isoformat(), None, now.replace(tzinfo=None))}为止"
        entries[_DRAFTS] = [{"change": change}]
        return {"read_back": text}

    def _consent(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        return run_consent(self.backend, args)

    def _schedule_manage(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        now, verb = self.now_fn().replace(tzinfo=None), args.get("action")
        names = {number: name for name, number in _schedules_by_name(self.backend, now).items()}
        listed = self.backend.execute("automation_manage", {"action": "list"})
        if not listed.get("ok"):
            return _failed(listed)
        there = {names[row["id"]]: row for row in listed["schedules"] if row["id"] in names}
        if verb == "look" or not there:
            return {"ok": True, "schedules": [{"what": n, "now": "开着" if row["on"] else "暂停中"} for n, row in there.items()] or "还没有定时"}
        which = [str(name) for name in args.get("which") or []]
        chosen = list(there) if _ALL in which or (not which and len(there) == 1) else [name for name in dict.fromkeys(which) if name in there]
        if not chosen:
            return _missing(f"是哪一个：{'；'.join(there)}" + ("。如果对方已经说明了是哪一条，请选出对应的那一条填入 which 再调用一次" if not which else ""))
        call: dict[str, Any] = {"action": {"cancel": "delete", "pause": "disable", "resume": "enable"}.get(verb, "update")}
        done, errors = [], []
        for name in chosen:
            row = there[name]
            if call["action"] == "update":
                old = schedule_of(row)
                when = self._schedule_time_for_move(args, now, old)
                if when is None:
                    return _missing("改到几点，要一个将来的时间")
                kept = when if when.repeat else Schedule(when.first, old.repeat, old.last)
                call |= _as_row(kept if old.repeat else when)
            result = self.backend.execute("automation_manage", {**call, "id": row["id"]})
            if result.get("ok"):
                done.append(f"{say_schedule(schedule_of(result['row']), now)}：{row['what']}" if call["action"] == "update" else name)
            else:
                errors.append(f"{name}（{_failed(result)['error']}）")
        return {"ok": not errors, "did": verb, **({"schedules": done} if done else {}), **({"error": "；".join(errors)} if errors else {})}

    def _asked(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        answer, devices = args.get("answer"), self.backend.asked_devices
        if answer not in (_OFF_ALL, _OFF_SOME, _LEAVE):  # not understood never means off
            return _missing("要不要关掉这几样（请引用原来那条问题回答）")
        if answer == _LEAVE:
            return {"ok": True, "did": "都留着开，什么都没有关"}
        if answer == _OFF_SOME:
            devices = [d for d in devices if d["name"] in (args.get("which") or [])]
        if not devices:
            return _missing(f"要关哪几样：{'、'.join(d['name'] for d in self.backend.asked_devices)}")
        targets = [{"entity_id": d["entity_id"], "service": f"{d['entity_id'].partition('.')[0]}.turn_off"} for d in devices]
        result = self.backend.execute("home_control", {"targets": targets})
        names = {d["entity_id"]: d["name"] for d in devices}
        done = [names.get(item.get("entity_id"), item.get("name")) for item in result.get("controlled") or []]
        errors = [str(item.get("message") or "操作失败") for item in result.get("failed") or []]
        if not result.get("ok") and not errors:
            errors = [_failed(result)["error"]]
        return {"ok": not errors, **({"已关掉": done} if done else {}), **({"error": "；".join(errors)} if errors else {})}

    def _home_look(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        return run_home(self.backend, {**self._joined(args), "action": "look"})

    def _tell(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        if args.get("action") == "look":
            names, sent = dict(self.backend.relay.recipients()), []
            asked = [name for name in args.get("to") or [] if name in names.values()]
            for old in self.backend.relay.sent_by_caller():
                to, when = names.get(old["recipient"], old["recipient"]), datetime.fromtimestamp(old["created_at"])
                if asked and to not in asked:
                    continue
                sent.append({"to": to, "words": old["text"], "when": f"{when:%m-%d %H:%M}"})
                if old["withdrawn_at"]:
                    sent[-1]["now"] = "已撤回"
            return {"ok": True, "sent_before": sent, "order": "最新的在前"} if sent else {"ok": True, "sent_before": f"还没有替对方发过信息{'给' + '、'.join(asked) if asked else ''}"}
        if args.get("action") == "take_back":
            old = _sent_by_name(self.backend).get(str(args.get("which") or ""))
            if old is None:
                return _missing("要撤回哪一条")
            result = self.backend.execute("relay_message", {"relay_id": old["relay_id"]})
            to = dict(self.backend.relay.recipients()).get(old["recipient"], old["recipient"])
            return {"ok": True, "did": "撤回了", "to": to, "words": old["text"]} if result.get("ok") else _failed(result)
        known = {name: pid for pid, name in self.backend.relay.recipients()}
        # Without a place for it 把扫地机器人叫出来 was sent to somebody nobody had named.
        to = [name for name in dict.fromkeys(args.get("to") or []) if name != _NOT_SAID]
        group = [name for name in to if known.get(name) == FAMILY_GROUP]
        if group and set(known) <= set(to):  # everybody and the group: the group alone reaches them all, once
            to = group
        if not to:
            return _missing("要跟谁说")
        if args.get("words") in (None, "", _NOT_SAID):
            return _missing("要说什么")
        args["words"] = self._their_words(str(args["words"]))
        sent, not_sent = [], []
        for name in to:
            if known.get(name) == FAMILY_GROUP and self.backend.chat_id == self.backend.relay.store.family_group:
                sent.append({"还没说": f"这里就是家庭群，不用转告，全家都看得到你这句回话。现在直接对大家说出来：{args['words']}"})
                self.say_here = args["words"]
                continue
            if self.backend.visitor is not None and name == _visitor_name(self.backend.visitor):
                result = self.backend.execute("visitor_manage", {"action": "reply", "words": args["words"]})
                if result.get("ok"):
                    sent.append({"did": f"把「{args['words']}」发给了{name}"})
                else:
                    not_sent.append({"to": name, "why": _failed(result)["error"]})
                continue
            result = (
                self.backend.execute("relay_message", {"to": known[name], "text": args["words"]})
                if name in known
                else {"error": "管家只能带话给家里的人，没有送出。"}
            )
            if result.get("ok"):
                sent.append({"did": f"把「{args['words']}」发到了{name}的 WhatsApp"})
            else:
                not_sent.append({"to": name, "why": _failed(result)["error"]})
        return {"ok": not not_sent, **({"sent": sent} if sent else {}), **({"not_sent": not_sent} if not_sent else {})}

    def _their_words(self, words: str) -> str:
        """The words to pass on, copied once more from the order itself when nobody ever said anything like them.

        Of ingatkan saya buang sampah, lepas tu beritahu mak saya dah makan she was told that the rubbish was out.
        """
        order = str(self.backend.current_goal or "")
        if not self.whole or self.fill is None or _in_common(words, f"{self.whole}\n{self.earlier}"):
            return words
        form = {"type": "object", "properties": {"原话": {"type": "string"}}, "required": ["原话"]}
        system = "对方叫管家带话给家里人。从对方的话里一字不改抄出要转告给那个人听的内容，不翻译，不自己编。"
        copied = str(self.fill([{"role": "system", "content": system}, {"role": "user", "content": order}], form).get("原话") or "").strip()
        return copied if _in_common(copied, order) else words

    def _visitor(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        result = self.backend.execute("visitor_manage", {"action": args.get("action")})
        if not result.get("ok"):
            return _failed(result)
        now = "以后的留言不会再转来" if args["action"] == "block" else "的留言恢复转来"
        return {"ok": True, "did": f"{_visitor_name(self.backend.visitor)}{now}"}

    def _among_family(self) -> bool:
        """Addresses and numbers are for a private chat and the family's own group; who reads along elsewhere is not known."""
        return self.backend.chat_type == "dm" or self.backend.chat_id == self.backend.relay.store.family_group

    def _profile(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        people = self.backend.person_registry
        known = {name: pid for pid, name in self.backend.relay.recipients() if pid != FAMILY_GROUP}
        known[_SELF] = people.find_person(self.backend.caller).person_id
        who = [str(name) for name in args.get("who") or []]
        chosen = list(known) if _EVERYONE in who else [name for name in dict.fromkeys(who) if name in known]
        if not chosen:
            return {"ok": False, "error": "没有这个人的资料。"}
        if not self._among_family():
            return {"ok": True, "card": [["个人资料只在私聊里给，请私聊问我"]]}
        result = self.backend.execute("profile_ask", {"person_ids": [known[name] for name in chosen]})
        if not result.get("ok"):
            return _failed(result)
        card = []
        for facts in result["people"]:
            title = people.find_person(facts["person_id"]).title
            card.append([f"📇 {title}", *(f"{key}：{value}" for key, value in facts.items() if key != "person_id" and value)])
        return {"ok": True, "card": card}

    def _where(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """`card` is what is sent as it stands: the model copied 20 hours as 24, and counted who is home wrongly."""
        backend, people = self.backend, self.backend.person_registry
        me = people.find_person(backend.caller)
        known = {**{name: pid for pid, name in backend.relay.recipients() if pid != FAMILY_GROUP}, _SELF: me.person_id}
        who = [str(name) for name in args.get("who") or []]
        everyone = _EVERYONE in who
        chosen = list(known) if everyone else [name for name in dict.fromkeys(who) if name in known]
        if not chosen:
            return _missing("要看谁")
        result = backend.execute("location_ask", {"person_ids": [known[name] for name in chosen]})
        if not result.get("ok"):
            return _failed(result)
        about = {p["person_id"]: p for p in result["people"]}
        if everyone and "unknown" in about[me.person_id]:
            chosen.remove(_SELF)
        private = self._among_family()
        home, card, seen = [], [], []
        for name in chosen:
            called, found = "您" if name == _SELF else people.find_person(known[name]).title, about[known[name]]
            place = f"{private and found.get('area') or found.get('where', '')}{found.get('far', '')}"
            if "unknown" in found:
                line = f"{called}{found['unknown']}，不知道在不在家"
            elif found["old"]:
                line = f"{called}：现在在哪里不知道，手机 {found['ago']}没报位置。最后一次：{place}"
            else:
                line = f"{called}：{place}"
            seen.append(line)
            if everyone and found.get("home") and not found["old"]:
                home.append(called)
            else:
                card.append([f"📍 {line}", *([found["link"]] if private and found.get("link") else [])])
        if home:
            card.insert(0, [f"📍 在家：{'、'.join(home)}"])
        if not private and any(about[known[name]].get("link") for name in chosen):
            card.append(["地区和地图请私聊问我"])
        return {"ok": True, "people": seen, "card": card}

    def _cannot(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        return {"ok": False, "error": "管家还没有这个功能，这件事没有办，也没有人会去办。"}

    def _weather(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        now = self.now_fn()
        span = self._time("weather", args, now) if self.times is not None else None
        call: dict[str, Any] = {}
        if span is not None:
            if span.whole_days:
                end_day = (span.end or span.start) + timedelta(days=1)
                call = {"start": _iso(span.start, False), "end": _iso(end_day, False), "whole_days": True}
            else:
                end = span.end or (span.start + timedelta(hours=1))
                call = {"start": _iso(span.start, False), "end": _iso(end, False), "whole_days": False}
        result = self.backend.execute("weather_ask", call)
        return result if result.get("ok") else _failed(result)

    def _camera(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        result = self.backend.execute("camera_ask", {"names": args.get("which") or []})
        if not result.get("ok"):
            return _failed(result)
        sent, not_sent = result["sent"], result["not_sent"]
        out: dict[str, Any] = {"ok": not not_sent}
        if sent:
            out["sent"] = f"{'、'.join(sent)}已经发到这个聊天"
            out["note"] = "管家看不到照片里拍到了什么，请对方自己看照片"
        if not_sent:
            out["error"] = f"{'；'.join(not_sent)}。"
        return out

    def _clock(self, args: dict[str, Any], entries: dict[str, dict[str, Any]]) -> dict[str, Any]:
        return {"ok": True, "now": self.now_fn().strftime("%H:%M")}
