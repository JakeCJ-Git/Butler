"""Butler's core on Alibaba's AgentScope: real conversation, native tools, automatic shortening of old turns."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from agentscope._utils._common import _json_loads_with_repair
from agentscope.agent import Agent, ContextConfig, InjectionConfig, ReActConfig
from agentscope.credential import OllamaCredential
from agentscope.exception import ToolJSONDecodeError
from agentscope.message import AssistantMsg, SystemMsg, TextBlock, ToolCallBlock, UserMsg
from agentscope.middleware import MiddlewareBase
from agentscope.model import ChatResponse, ChatUsage, OllamaChatModel
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState
from agentscope.tool import FunctionTool, ToolChoice, Toolkit
import httpx
import jsonschema
from ollama import AsyncClient, Client
from ollama import ChatResponse as OllamaChatResponse
from ollama import ResponseError

from . import matters as open_matters
from .agent_home import spaced
from .agent_tools import (
    _DRAFTS, _PENDING_SCHEDULE, ABILITIES, CHAT, DROPPED, INTENTS, TELL_JOBS, ButlerTools, for_one_answer, for_one_decision,
    for_one_job,
)
from .controller import ButlerConfig, RunTrace
from .own_settings import RIGHTS, for_one_right
from .time_reader import TimeReader
from .veil import Veil

logger = logging.getLogger(__name__)

TIMEZONE = "Asia/Kuala_Lumpur"
_REPLY_TOKENS = 1024  # one sentence can ask for eight things
CONTEXT_TOKENS = 8192  # measured on the RTX 3070: 3.5 GB of video memory, 0.3 GB more than 4096
# Of the conversation alone. The other 4400 of the 8192 are for the instructions, the forms on offer, the results of
# this turn and the answer. All forms together were counted before, though one or two are sent: the conversation was
# full after a few turns, and then everything was dropped.
_FULL_TOKENS = 3800
_KEEP_TOKENS = 2200
_REAL_PER_COUNTED = 1.7  # AgentScope counts bytes / 4, too low for Chinese; 1.38 to 1.65 measured on 16 requests
_REPLY_TIMEOUT_S = 180
# Only with a second model: how long the local server gets for one request (the limit voice.py gives the local speech
# server), and how long it is then left alone (the cooldown_time of LiteLLM's example).
# https://docs.litellm.ai/docs/proxy/reliability
_LOCAL_TIMEOUT_S = 60
_COOLDOWN_S = 30
# Who may do what is decided per person in the backend, not by AgentScope's own confirmation prompt.
_ALLOWED = PermissionDecision(behavior=PermissionBehavior.ALLOW, message="checked in the backend")


# As in AgentScope 1.0 (ReActAgent.finish_function_name): answering is a tool call too. With answers as plain
# text, one claim without a tool call in the history taught the 4B model to claim the next actions as well.
def _reply_tool(address: str, chatting: bool = False) -> dict[str, Any]:
    # The form of address belongs to the answer: in the instructions the model took it for the person's name.
    text = {"type": "string", "description": f"称呼对方「{address or '您'}」"}
    return {
        "type": "function",
        "function": {
            "name": "reply",
            # Asked for a result when there was none, the model made one up: 已经帮您联系客服.
            "description": "顺着对方的话回一句。" if chatting else "把结果回话给对方，或者闲聊。",
            "parameters": {"type": "object", "properties": {"text": text}, "required": ["text"]},
        },
    }


def _answers_as_calls(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for message in history:
        if message["role"] == "assistant" and message.get("content") and not message.get("tool_calls"):
            call = {"function": {"name": "reply", "arguments": {"text": message["content"]}}}
            out.append({"role": "assistant", "content": "", "tool_calls": [call]})
            out.append({"role": "tool", "tool_name": "reply", "content": "已送出"})
        else:
            out.append(message)
    return out


def _calls_as_answers(blocks: Any) -> list[Any]:
    calls = [b for b in blocks if isinstance(b, ToolCallBlock)]
    if all(c.name != "reply" for c in calls):
        return list(blocks)
    if any(c.name != "reply" for c in calls):
        return [b for b in blocks if getattr(b, "name", None) != "reply"]  # the answer comes after the results
    return [TextBlock(text=str(json.loads(c.input).get("text") or "")) for c in calls]


# The answer is written from a clean page: the instructions with what really happened, and the person's words alone as
# their turn, so that the reply follows their language. With the old chat, ten shapes of tool results and the Chinese
# form of a reply tool in front of it, the model answered English and Malay in Chinese. The lines are plain Chinese,
# as it reads that best: told in an English status word, it said 已记下 for what was not saved.
_SKILLS = {
    "tell": "带话给家里人", "where": "看家人在哪", "profile": "看家人的个人资料", "weather": "查天气", "home": "控制家里设备", "home_look": "看设备状态",
    "calendar": "日历", "reminder": "提醒", "list": "清单", "memory": "记事", "file": "找和发文件",
    "schedule": "给设备定时", "schedule_save": "给设备定时", "schedule_manage": "给设备定时", "feedback": "记反馈",
    "camera": "看摄像头", "clock": "报时间", "history": "翻聊天记录", "guest": "访客登记", "asked": "控制家里设备",
    "notice": "开关通知", "allow": "改谁可以看、可以用", "names": "改叫法或房间", "consent": "回答给不给别人文件",
}
_DID = {
    "add": "新增", "change": "修改", "later": "推后", "earlier": "提前", "cancel": "取消", "restore": "恢复", "look": "查看",
    "done": "划掉", "remove": "删掉", "save": "保存", "search": "查找", "find": "查找", "delete": "删掉", "share": "分享",
    "send": "发送", "take_back": "撤回", "on": "打开", "off": "关掉", "set": "调", "change_time": "改时间", "pause": "暂停",
    "resume": "恢复",
}
_LABELS = {
    "events": "日程", "title": "名称", "when": "时间", "calendar": "哪个日历", "period": "查的日子", "reminders": "提醒",
    "reminder": "提醒", "text": "内容", "whom": "提醒谁", "repeat": "重复", "list": "清单", "things": "东西",
    "found": "记着的", "memory": "内容", "who_can_see": "谁看得到", "sent": "送到了", "not_sent": "没送到", "to": "给",
    "why": "原因", "words": "原话", "error": "原因", "not_done": "没做成的", "done": "做好的", "already": "本来就是这样的",
    "devices": "设备", "name": "名字", "state": "状态", "files": "文件", "file": "文件", "sent_to": "发给", "people": "家人",
    "who": "谁", "where": "地点", "updated": "几时的消息", "unknown": "不知道的", "now": "现在", "what": "要办的事",
    "schedules": "定时", "sent_before": "以前发过的", "weather": "天气", "room": "房间", "device": "设备",
    "whose": "谁的", "contents": "里面写着", "expiry": "到期", "visibility": "谁能看", "notes": "备注", "note": "注意",
    "waiting": "情况", "notices": "通知", "candidates": "只是有点像的", "saved": "存好的", "board": "哪个清单", "how_long": "多久", "nicknames": "叫法",
    "can_be_set_to": "可以选的",
}
_BOARDS = {"todo": "待办", "shopping": "购物", "craving": "想吃", "wishlist": "愿望", "recipe": "食谱", "bills": "账单"}


_PLACES = {"here": "这个聊天", "dm": "私聊"}


def _plain(value: Any) -> str:
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            # ids are for the next call, not for the person; an English "did" is the action already named
            if key in ("ok", "order", "card") or key.endswith("_id") or item in (None, "", [], {}) or isinstance(item, bool):
                continue
            if key == "did" and str(item).isascii():
                continue
            if key in ("title", "things", "text"):  # names of the person's own: unmarked, they came out translated
                item = [f"「{one}」" for one in item] if isinstance(item, list) else f"「{item}」" if key != "things" else item
            text = _plain(_BOARDS.get(item, item) if key == "board" else _PLACES.get(item, item) if key == "to" and isinstance(item, str) else item)
            parts.append(f"{_LABELS[key]}：{text}" if _LABELS.get(key) else text)
        return "，".join(parts)
    if isinstance(value, list):
        return ("；" if any(isinstance(item, dict) for item in value) else "、").join(map(_plain, value))
    return str(value).replace("请如实告诉对方。", "")


def _is_look(name: str, args: dict[str, Any]) -> bool:
    return name in ("home_look", "where", "profile", "weather", "clock") or args.get("action") in ("look", "search", "find")


def _may_go_on(call: dict[str, Any]) -> bool:
    """Whether another call may follow this one: find then send, look then switch, or a second try after a refusal."""
    name, result = call["tool"], call["result"]
    if "再调用一次" in str(result):  # our own tools ask for it in these words
        return True
    if result.get("missing") or result.get("read_back") or result.get("waiting") or name == "cannot":
        return False
    if not result.get("ok", True):
        return True
    # The forms of lists, memories, timers and messages offer the real entries, so there is nothing to look up first.
    # After a look at the messages the last one was taken back unasked.
    return name == "home_look" or name in ("file", "calendar", "reminder") and _is_look(name, call["args"])


def _finished(result: dict[str, Any]) -> bool:
    return bool(result.get("ok", True)) and not any(result.get(key) for key in ("missing", "read_back", "waiting"))


def _entry(name: str, args: dict[str, Any], result: dict[str, Any]) -> str:
    """One thing that happened: how it ended, what was asked for, and the facts."""
    action = str(args.get("action") or "")
    job = _SKILLS.get(name, "这件事") + (f"·{_DID[action]}" if action in _DID else "")
    asked = {key: value for key, value in args.items() if key not in ("action", "keywords") and not key.endswith("_id") and value != "没说"}
    if name == "file" and ("file" in result or isinstance(result.get("files"), list)):  # picked names were told as waiting too
        asked.pop("which", None)
    if name == "camera":  # what was sent or not is in the result, with the real names
        asked.pop("which", None)
    if missing := result.get("missing"):
        # Listed like the other facts, the time and name asked for read as saved: "I've added lunch", and then a question.
        missing = str(missing).removeprefix("还没有改动，需要问清楚：")
        ask = f"缺{missing}，所以{{}}。要问对方：{missing}？"
        if name in ("calendar", "reminder", "list", "memory"):
            kind = _SKILLS[name]
            # Labelled fields, 内容：收衣服, were told as added; the bare words were not.
            words = "，".join(map(_plain, asked.values()))
            # the tool's own sentence about what was not done, where it has one, was understood best
            return f"【没有存】对方想记进{kind}：{words}。" + (result.get("ask") or ask.format(f"{kind}里现在没有这一条"))
        return f"【没有办，也没有存】{job}：{_plain(asked)}。" + ask.format("现在什么都没有做")
    failed = not result.get("ok", True) and not result.get("read_back")
    if result.get("waiting"):
        state = "还没发，在等本人同意"
    elif result.get("read_back"):
        state = "还没有存，要对方确认"
    elif failed:
        some = any(result.get(key) for key in ("sent", "done", "things", "saved", "schedules", "already"))
        state = "只办成了一部分" if some else "没办成"
    elif _is_look(name, args):
        nothing = any(isinstance(v, str) and v.startswith(("没", "空", "还没")) for v in result.values())
        state = "什么都没查到" if nothing else "查到了"
    elif result.get("changed") is False:
        state = "本来就是这样，没有改"
    else:
        state = "办好了"
    facts = {**asked, **result}
    if action in ("done", "remove") and "things" in facts:  # beside what was not on the list, 东西 did not say done
        facts["done"] = [f"「{thing}」" for thing in facts.pop("things")]
    line = f"【{state}】{job}：{_plain(facts)}"
    # Without it, after a fault of the butler's own: 现在已帮你重新记好了.
    return f"{line.rstrip('。')}。现在还是没有办成。" if state == "没办成" else line


def _training_sample(tools: list[dict[str, Any]] | None, history: list[dict[str, Any]], answer: Any) -> dict[str, Any]:
    """The conversation in the format of ms-swift, Alibaba's training tool.

    https://github.com/modelscope/ms-swift/blob/main/docs/v4/source/Instruction/Agent-support.md
    """
    messages: list[dict[str, str]] = []

    def add_call(name: str, arguments: Any) -> None:
        arguments = json.loads(arguments or "{}") if isinstance(arguments, str) else arguments
        content = json.dumps({"name": name, "arguments": arguments}, ensure_ascii=False)
        messages.append({"role": "tool_call", "content": content})

    for message in history:
        role = "tool_response" if message["role"] == "tool" else message["role"]
        if message.get("content"):
            messages.append({"role": role, "content": message["content"]})
        for call in message.get("tool_calls") or []:
            add_call(call["function"]["name"], call["function"]["arguments"])
    for block in answer:
        if isinstance(block, ToolCallBlock):
            add_call(block.name, block.input)
        elif isinstance(block, TextBlock) and block.text:
            messages.append({"role": "assistant", "content": block.text})
    return {"tools": tools or [], "messages": messages}


_MOST_CALLS = 8  # several reminders in one message are several calls
# How a message is cut, shown and not only told: every night at 11 | the lights off were two orders, and the lights went off
# at once. Of 33 messages 15 were cut right before and 30 with these; of 13 that were never looked at, 11.
_CUT = [
    ("tomorrow at 6 open the curtain", ["tomorrow at 6 open the curtain"]),
    ("把窗帘拉上，后天早上十点提醒我浇花，清单加电池和胶带", ["把窗帘拉上", "后天早上十点提醒我浇花", "清单加电池和胶带"]),
    ("esok pukul 5 petang ingatkan saya ambil anak", ["esok pukul 5 petang ingatkan saya ambil anak"]),
]
_DECIDED = {"save_yes": "对", "save_no": "不要"}
_HEARD = "only_heard"  # kept with a message that was only thanks or OK


def _calls_format(functions: list[dict[str, Any]], most: int) -> dict[str, Any]:
    """Ollama has no tool_choice; its structured output gives the same as "required": calls and nothing else.

    The shape is the one Alibaba's intent model answers with, a list of calls. All tools stay open, because one
    sentence can hold orders for several of them.
    """
    calls = [
        {
            "type": "object",
            "properties": {"name": {"type": "string", "enum": [f["name"]]}, "arguments": f["parameters"]},
            "required": ["name", "arguments"],
        }
        for f in functions
    ]
    return {"type": "array", "items": {"anyOf": calls}, "minItems": 1, "maxItems": most}


def _forced_calls(blocks: Any) -> list[Any]:
    try:
        calls = json.loads("".join(b.text for b in blocks if isinstance(b, TextBlock)))
    except json.JSONDecodeError:  # cut off at the token limit
        return list(blocks)
    return [
        ToolCallBlock(id=uuid.uuid4().hex, name=c["name"], input=json.dumps(c["arguments"], ensure_ascii=False)) for c in calls
    ]


def _fits(call: ToolCallBlock, form: dict[str, Any]) -> bool:
    """Whether AgentScope will run this call: the same repair and the same check, before it is handed over."""
    try:
        jsonschema.validate(_json_loads_with_repair(call.input, form), form)
    except (jsonschema.ValidationError, ToolJSONDecodeError):
        return False
    return True


def _openai_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ollama's chat history in OpenAI's shape, where every call has an id and its result names it."""
    out: list[dict[str, Any]] = []
    waiting: list[str] = []
    for number, message in enumerate(messages):
        sent: dict[str, Any] = {"role": message["role"], "content": message.get("content") or ""}
        if calls := message.get("tool_calls"):
            sent["tool_calls"] = []
            for index, call in enumerate(calls):
                arguments = call["function"].get("arguments") or {}
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                waiting.append(f"call_{number}_{index}")
                function = {"name": call["function"]["name"], "arguments": arguments}
                sent["tool_calls"].append({"id": waiting[-1], "type": "function", "function": function})
        if message["role"] == "tool":
            sent["tool_call_id"] = waiting.pop(0) if waiting else f"call_{number}"
        out.append(sent)
    return out


# 500 and up is how Ollama says it cannot load the model or its runner died
_LOCAL_ERRORS = (ConnectionError, httpx.TransportError, ResponseError)


class SecondModel:
    """Takes the same request to an OpenAI compatible server when the local one does not answer or fails.

    AgentScope's own fallback_model is not used: it needs the openai package, also switches on a wrong request, and
    does not see the requests made outside of the agent (intents, choose_one, fill).
    """

    def __init__(self, url: str, key: str, model: str) -> None:
        self.url = url.rstrip("/") + "/chat/completions"
        self._key, self.model = key.strip(), model
        self._local_down_until = 0.0

    def around(self, local: Any) -> Any:
        async def chat(**request: Any) -> Any:
            if time.monotonic() >= self._local_down_until:
                try:
                    return await local.chat(**request)
                except _LOCAL_ERRORS as exc:
                    self._failed(exc)
            return await asyncio.to_thread(self.ask, request)

        return SimpleNamespace(chat=chat)

    def around_sync(self, local: Any) -> Any:
        def chat(**request: Any) -> Any:
            if time.monotonic() >= self._local_down_until:
                try:
                    return local.chat(**request)
                except _LOCAL_ERRORS as exc:
                    self._failed(exc)
            return self.ask(request)

        return SimpleNamespace(chat=chat)

    def _failed(self, exc: Exception) -> None:
        """Go on to the second model, or raise: a status below 500 means the request itself is wrong."""
        if isinstance(exc, ResponseError) and exc.status_code < 500:
            raise exc
        self._local_down_until = time.monotonic() + _COOLDOWN_S
        logger.warning("The local model did not answer (%s)", type(exc).__name__)

    def ask(self, request: dict[str, Any]) -> OllamaChatResponse:
        options = request.get("options") or {}
        body: dict[str, Any] = {"model": self.model, "messages": _openai_messages(request["messages"]), "stream": False}
        if request.get("tools"):
            body["tools"] = request["tools"]
        if request.get("format"):
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "form", "schema": request["format"]}}
        for ours, theirs in (("temperature", "temperature"), ("top_p", "top_p"), ("num_predict", "max_tokens")):
            if ours in options:
                body[theirs] = options[ours]
        body["reasoning_effort"] = "none"  # think=False, as Ollama's own OpenAI endpoint names it
        try:
            try:
                answer = self._post(body)
            except urllib.error.HTTPError as exc:
                if exc.code != 400:
                    raise
                del body["reasoning_effort"]  # not every server knows it
                answer = self._post(body)
        except urllib.error.HTTPError as exc:  # the server's words are left out: they may repeat the key
            raise RuntimeError(f"The second model refused the request: HTTP {exc.code}") from None
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"The second model did not answer: {type(exc).__name__}") from None
        choice, usage = answer["choices"][0], answer.get("usage") or {}
        calls = []
        for call in choice["message"].get("tool_calls") or []:
            try:
                arguments = json.loads(call["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                arguments = {}
            calls.append({"function": {"name": call["function"]["name"], "arguments": arguments}})
        logger.warning("The second model %s answered", self.model)
        return OllamaChatResponse(
            message={"role": "assistant", "content": choice["message"].get("content") or "", "tool_calls": calls or None},
            done_reason=choice.get("finish_reason"),
            prompt_eval_count=usage.get("prompt_tokens"),
            eval_count=usage.get("completion_tokens"),
        )

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        request = urllib.request.Request(self.url, json.dumps(body).encode(), headers)
        with urllib.request.urlopen(request, timeout=_LOCAL_TIMEOUT_S) as response:
            return json.load(response)


def _only_way(slots: dict[str, Any]) -> dict[str, Any] | None:
    """The arguments of a form that leaves nothing to choose; None when there is something to fill in."""
    options = {name: slot.get("enum") or [] for name, slot in (slots.get("properties") or {}).items()}
    return None if any(len(choices) != 1 for choices in options.values()) else {name: choices[0] for name, choices in options.items()}


class LocalModel(OllamaChatModel):
    """AgentScope's Ollama model with this model's options and a token count that is right for Chinese."""

    address: str = ""  # what to call the person being answered
    veil = Veil()
    labels: dict[str, str] = {}  # the family as they stand in the forms -> what the butler says for them
    family = ""  # 弟弟＝二少爷、妈妈＝夫人, as the person being answered calls them
    last_request: tuple[Any, Any, Any] | None = None  # tools, messages and answer of the latest call
    last_intents: list[str] | None = None
    orders = 0  # in the message being answered; two reminders are two
    about: dict[str, str] = {}  # what a tool is for in this turn, where it differs from INTENTS
    chatting = False
    asking_abilities = False
    most_calls = _MOST_CALLS
    dropping = False  # the first question said that the unfinished job is off
    tell_job = ""  # send, look or take_back, once it is known
    decided = ""  # 对 or 不要 to what was read back: left open in the form, tak payah was understood and then filled in as 对
    right = ""  # which of RIGHTS a message about permissions is about, once that is known
    spaced: Callable[[str], str] | None = None  # sets the home's own names apart, for the home form only
    question = ""  # a question of the butler's that the person quoted, or was asked last
    answering: dict[str, Any] = {}  # the tool that takes the answer to it
    answered = ""  # which of its answers was given, once that is known
    meant = ""  # that answer in Chinese
    resumed = ""  # the unfinished matters this message is answering
    by_person: Callable[[str], str] = staticmethod(lambda text: text)  # 我爸 as the person it is, which the veil makes a title

    def __init__(
        self, *, model: str, base_url: str, num_ctx: int, keep_alive: str | int | None, second: SecondModel | None = None
    ) -> None:
        super().__init__(
            credential=OllamaCredential(host=base_url),
            model=model,
            stream=False,
            context_size=num_ctx,
            parameters=OllamaChatModel.Parameters(thinking_enable=False),
        )
        self._keep_alive = keep_alive
        self._form_client = Client(host=base_url, timeout=_REPLY_TIMEOUT_S)  # tools are not async
        if second is not None:
            self.client = second.around(AsyncClient(host=base_url, timeout=_LOCAL_TIMEOUT_S))
            self._form_client = second.around_sync(Client(host=base_url, timeout=_LOCAL_TIMEOUT_S))

    async def _call_api(self, model_name: str, messages: list, tools: list | None = None, tool_choice: Any = None, **kwargs: Any) -> Any:
        started = datetime.now()
        history = await self.formatter.format(messages)
        shown, _ = self._format_tools(tools, tool_choice)
        if shown and tool_choice is not None and tool_choice.tools:
            shown = sorted(shown, key=lambda t: tool_choice.tools.index(t["function"]["name"]))
        if self.tell_job:
            shown = [for_one_job(t, self.tell_job) if t["function"]["name"] == "tell" else t for t in shown or []]
        if self.decided:
            shown = [for_one_decision(t, self.decided) if t["function"]["name"] == "schedule_save" else t for t in shown or []]
        if self.right:
            shown = [for_one_right(t, self.right) if t["function"]["name"] == "allow" else t for t in shown or []]
        if self.answered:
            allowed = self.answering["answers"][self.answered][0]
            left = ["which"] if self.answered in self.answering["which_for"] else []
            last = max(i for i, m in enumerate(history) if m["role"] == "user")  # from the words alone, tutup aircond je switched all off
            history = [*history[:last], {**history[last], "content": f"{history[last]['content']}（意思是：{self.meant}）"}, *history[last + 1 :]]
            shown = [for_one_answer(t, allowed, left) if t["function"]["name"] == self.answering["name"] else t for t in shown or []]
        if self.resumed:  # what 晚上八点 is for may be several messages back
            last = max(i for i, m in enumerate(history) if m["role"] == "user")
            history = [*history[:last], {**history[last], "content": f"{history[last]['content']}（这是在回答还没办完的：{self.resumed}）"}, *history[last + 1 :]]
        # not when AgentScope asks for a summary or a call is required
        talking = bool(shown) and (tool_choice is None or tool_choice.mode == "auto")
        plain = history
        if shown:
            history = _answers_as_calls(history)
        if talking:
            shown = [*shown, _reply_tool(self.address, chatting=self.chatting)]
        offered_tools = {t["function"]["name"] for t in shown or []} - {"reply"}
        apart = self.spaced if "home" in offered_tools and offered_tools <= {"home", "home_look"} else None

        async def ask(output_format: dict[str, Any] | None, history: list[dict[str, Any]]) -> Any:
            if apart:
                last = max(i for i, m in enumerate(history) if m["role"] == "user")
                content = history[last]["content"]
                history = [*history[:last], {**history[last], "content": apart(content)}, *history[last + 1 :]]
            return await self._parse_completion_response(
                started,
                await self.veil.ask(
                    self.client,
                    model=model_name,
                    messages=history,
                    tools=shown,
                    format=output_format,
                    think=False,
                    stream=False,
                    keep_alive=self._keep_alive,
                    # The model file ships presence_penalty 1.5, which punishes repeating the person's own words.
                    options={
                        "num_ctx": self.context_size,
                        "num_predict": _REPLY_TOKENS,
                        "temperature": 0.0,
                        "top_p": 0.9,
                        "repeat_penalty": 1.0,
                        "presence_penalty": 0.0,
                    },
                ),
            )

        required = bool(shown) and tool_choice is not None and tool_choice.mode == "required"
        settled = [_only_way(t["function"]["parameters"]) for t in shown or []]
        if required and None not in settled:
            calls = [
                ToolCallBlock(id=uuid.uuid4().hex, name=t["function"]["name"], input=json.dumps(args, ensure_ascii=False))
                for t, args in zip(shown, settled)
            ]
            self.last_request = (shown, history, calls)
            if len(calls) > 1:
                self.orders = max(self.orders, len(calls))
            return ChatResponse(content=calls, is_last=True, usage=ChatUsage(input_tokens=0, output_tokens=0, time=0.0))

        response = None
        try:
            response = await ask(None, history)
        except ResponseError as exc:
            # Also what Ollama says when the model wrote a call it cannot read: XML syntax error, unexpected EOF.
            if exc.status_code < 500 or not shown:
                raise
            logger.warning("The answer could not be read, asking again in the fixed format: %s", str(exc)[:80])
        offered = {t["function"]["name"] for t in shown or []}  # it also calls reply, which it saw itself use before
        forms = {t["function"]["name"]: t["function"] for t in shown or [] if t["function"]["name"] != "reply"}
        filled = [b for b in response.content if isinstance(b, ToolCallBlock) and b.name in forms] if response else []
        misfilled = [b.name for b in filled if not _fits(b, forms[b.name]["parameters"])]
        if response is None or required and not filled or misfilled:
            # Its own way of calling fills in the arguments better, so the fixed format is only for when it just talks,
            # or filled in what the form does not have. Sent back as an error, with reply open again, it answered that
            # the sharing was switched off, and it was not.
            # Its earlier answers go back to plain text there: shown as calls of reply, it answered with reply once more.
            if misfilled:
                logger.warning("The form of %s was filled in wrongly, asking again in the fixed format", ", ".join(misfilled))
            again = [forms[name] for name in dict.fromkeys(b.name for b in filled)] or [t["function"] for t in shown]
            response = await ask(_calls_format(again, self.most_calls), plain)
            response.content = _forced_calls(response.content)
        if required and filled:
            # Having filled in the form it also called reply, which is not there; taken for a form that was refused, the
            # same message was asked for again and went out ten times.
            response.content = [b for b in response.content if not isinstance(b, ToolCallBlock) or b.name in forms]
        self.last_request = (shown, history, response.content)
        tool_calls = [b for b in response.content if isinstance(b, ToolCallBlock) and b.name in offered]
        if len(tool_calls) > 1:
            self.orders = max(self.orders, len(tool_calls))
        if talking or not shown:
            response.content = _calls_as_answers(response.content)
        return response

    async def intents(
        self, text: str, names: list[str], before: str = "", waiting: dict[str, str] | None = None
    ) -> list[str]:
        """Everything the message asks for, in order; empty when it is only talk.

        `before` is what the butler said last: 三点 means nothing without 几点提醒您？ `waiting` is the job that question
        was about, as in Rasa's forms, which stay active until the slot is filled, dropped or something else comes up.
        Without it only 16 of 30 answers such as 我明天回来 were taken for one; the butler then said it had passed them on.
        https://rasa.com/docs/rasa/forms
        """
        tags = {chr(65 + i): name for i, name in enumerate(n for n in INTENTS if n in names)}
        extra = ([DROPPED] if waiting and "schedule_save" not in names else []) + [ABILITIES, CHAT]
        about = [self.about.get(name, INTENTS[name]) for name in tags.values()] + extra
        abilities_tag = chr(65 + len(about) - 2)
        described = {chr(65 + i): what for i, what in enumerate(about)}
        system = (
            "You are Qwen, created by Alibaba Cloud. You are a helpful assistant.\n"
            f"You should choose tags from the tag list:\n{json.dumps(described, ensure_ascii=False)}\n"
            # Asked for one tag it named only the first of 关灯，然后跟我妈说我先睡了 in 14 of 15 such messages.
            "Reply with one tag for each thing the message asks for, in order, nothing else."
        )
        said = f"管家上一句：{before}\n对方现在说：{text}" if before else text
        self.dropping = False
        if waiting:
            job = (self.about.get(waiting["tool"]) or INTENTS.get(waiting["tool"], "")).partition("：")[0] or "设备定时"
            said = f"管家正在办：{job}，还缺：{waiting['missing']}\n{said}"
            system += f"\nIf the user is answering what {job} is missing, choose its tag."
        self.asking_abilities = False
        response = await self.veil.ask(
            self.client,
            model=self.model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": said}],
            think=False,
            keep_alive=self._keep_alive,
            options={"num_ctx": self.context_size, "num_predict": 6, "temperature": 0.0, "repeat_penalty": 1.0, "presence_penalty": 0.0},
        )
        content = response.message.content or ""
        named = [tags[c] for c in content if c in tags]
        self.dropping = DROPPED in extra and not named and chr(65 + len(about) - 3) in content
        self.asking_abilities = not named and abilities_tag in content
        self.orders, self.last_intents = len(named), list(dict.fromkeys(named))
        return self.last_intents

    async def just_intents(self, said: str, names: list[str]) -> list[str]:
        """What these words ask for, leaving what is known of the whole message as it was."""
        found = self.orders, self.last_intents, self.dropping, self.asking_abilities
        named = await self.intents(said, names)
        self.orders, self.last_intents, self.dropping, self.asking_abilities = found
        return named

    async def only_thanks(self, said: str, names: list[str], before: str) -> bool:
        """Whether 好的 or 谢谢 only takes note of what the butler has just told.

        After 已把这句话发给小芳 the first question took 谢谢 for one more message, and it was sent to her. In the data for
        spoken dialogue systems thanks and acknowledging are acts of their own beside the wish: https://aclanthology.org/W14-4337/
        Asked for the act alone, 32 of 229 orders passed for thanks; so first the words by themselves must ask for nothing.
        """
        if await self.just_intents(said, names):
            return False
        acts = ["对管家下指令，或问管家事情", "回答管家刚才的问题", "要管家跟别人道谢或说句话", "管家没有在问，对方只是跟管家道谢，或表示知道了"]
        tags = {chr(65 + i): act for i, act in enumerate(acts)}
        return await self.choose_one(f"管家上一句：{before}\n对方现在说：{said}", tags) == "D"

    async def said_to_the_butler(self, said: str, names: list[str]) -> bool:
        """Whether what looked like a message to pass on is said to the butler itself.

        在吗 after 已打开 was sent to a brother nobody had named; without the line before it, it asks for nothing. That alone
        would drop 再发一次, so both must agree: of 27 greetings, orders to pass on and follow-ups all came out right.
        """
        if "tell" in await self.just_intents(said, names):
            return False
        tags = {
            "A": "话里有另一个人要收到信息（名字、称呼、他、她、大家、群里），或要重发、撤回带过的话",
            "B": "没有别人，对方直接在跟管家说话（打招呼、问管家在不在、聊天）",
        }
        return await self.choose_one(said, tags) == "B"

    async def only_heard(self, said: str, before: str) -> bool:
        """Of a message that seems to ask for nothing: whether it leaves the conversation where it was, or tells something new.

        Without this second question the first two are done, said to a shopping list, passed for thanks and nothing was ticked off.
        """
        tags = {"A": "只是道谢，或表示听到了管家上一句", "B": "开了新的话题，或讲了自己的事、心情，或打招呼"}
        return await self.choose_one(f"管家上一句：{before}\n对方现在说：{said}", tags) == "A"

    async def meaning(self, said: str) -> str:
        """What a reply to a question says, in Chinese: chosen from directly, a Malay one for leaving was read as yes."""
        response = await self.veil.ask(
            self.client,
            model=self.model,
            messages=[
                {
                    "role": "system",
                    "content": "You are Qwen, created by Alibaba Cloud. You are a helpful assistant.\n"
                    "把对方这句话照原意译成中文，只给译文。回话可能是马来语口语、英语或中文。",
                },
                {"role": "user", "content": said},
            ],
            think=False,
            keep_alive=self._keep_alive,
            options={"num_ctx": self.context_size, "num_predict": 40, "temperature": 0.0, "repeat_penalty": 1.0, "presence_penalty": 0.0},
        )
        return (response.message.content or "").strip()

    async def choose_one(self, said: str, choices: dict[str, str]) -> str:
        """One-letter follow-up question when a wish needs a sub-choice without changing INTENTS."""
        system = (
            "You are Qwen, created by Alibaba Cloud. You are a helpful assistant.\n"
            f"Choose the one tag that fits best:\n{json.dumps(choices, ensure_ascii=False)}\n"
            "Reply with one letter, nothing else."
        )
        response = await self.veil.ask(
            self.client,
            model=self.model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": said}],
            think=False,
            keep_alive=self._keep_alive,
            options={"num_ctx": self.context_size, "num_predict": 2, "temperature": 0.0, "repeat_penalty": 1.0, "presence_penalty": 0.0},
        )
        content = (response.message.content or "").strip()
        return next((key for key in choices if key in content), next(iter(choices)))

    def fill(self, messages: list[dict[str, str]], form: dict[str, Any]) -> dict[str, Any]:
        """A small form filled in by the model; empty when it runs past the limit."""
        response = self.veil.ask_now(
            self._form_client,
            model=self.model,
            messages=messages,
            format=form,
            think=False,
            keep_alive=self._keep_alive,
            options={"num_ctx": self.context_size, "num_predict": 120, "temperature": 0.0, "repeat_penalty": 1.0, "presence_penalty": 0.0},
        )
        try:
            return json.loads(response.message.content or "{}")
        except json.JSONDecodeError:
            return {}

    async def count_tokens(self, messages: list, tools: list | None) -> int:
        return int(await super().count_tokens(messages, tools) * _REAL_PER_COUNTED)


_IN_CHINESE = "用中文回。"
# Short on purpose: with "not the butler reminding" in it, 吃药那个不用提醒了 was taken for a message to somebody.
# Who the butler is, as the family wants him. How he says it, never what: the facts come from the tools alone.
_CHARACTER = (
    "你的性子：一位阅历很深、很有智慧的老管家。话少，沉稳，带一点清冷，不撒娇、不奉承、不大惊小怪；"
    "可是心细，听得出对方累不累、急不急，关心藏在平淡的一句话里。说话像老人家聊天，不像客服。"
)
_MANNER = "口气沉稳简短，像一位老管家。"
_TELL_ANOTHER = "叫家里另一个人去做（叫他、告诉他、tell him to），管家只带话"
# Kinds that are one job: a look and a switch, a reminder and the list of timers it may turn out to mean.
_ONE_JOB = ({"home", "home_look"}, {"reminder", "schedule", "schedule_save", "schedule_manage"})


class IntentMiddleware(MiddlewareBase):
    """First what the message is about, then the call, as Alibaba Cloud Model Studio describes for Qwen.

    Its function calling guide says a model may judge that no tool is needed when one is, and that a call can be
    forced when the kind of question is known. The kind comes from the prompt of its intent detection guide, one
    letter per intent, which answers in about 0.1 s.
    https://help.aliyun.com/zh/model-studio/qwen-function-calling
    https://help.aliyun.com/zh/model-studio/intent-detect-capability
    """

    chatting = heard = False

    def __init__(
        self, caller: str = "", abilities: str = "", matters: list[dict[str, Any]] | None = None,
        entries: dict[str, Any] | None = None,
        trace: RunTrace | None = None, skills: list[str] | None = None,
    ) -> None:
        self._skills = skills or []
        self._caller = caller
        self.tools: Any = None
        self.in_the_group = False  # what is said here is read by the whole family
        self._trace = trace
        self._answering = False
        self._abilities = abilities
        self._matters = matters or []
        self._entries = entries if entries is not None else {}
        self._waiting: dict[str, Any] | None = None  # the matter this message may be about
        self.answered: list[dict[str, Any]] = []
        self.dropped: list[dict[str, Any]] = []
        self._offered: list[str] = []
        self._jobs: list[str] = []
        self._asking_abilities = False
        self._orders: list[tuple[str, str]] = []  # still to do: the tool, and the words it was ordered with
        self._order: tuple[str, str] | None = None  # the one being done
        self._tried = False  # a second time
        self._leans = True  # on what else the message says
        self._message = ""
        self._earlier: set[str] = set()  # the calls made for the orders before it

    @staticmethod
    def _schedule_names(schemas: list[dict[str, Any]]) -> list[str]:
        for tool in schemas:
            if tool["function"]["name"] == "schedule_manage":
                enum = (((tool["function"].get("parameters") or {}).get("properties") or {}).get("which") or {}).get("items", {}).get("enum") or []
                return [str(n) for n in enum if n != "全部"]
        return []

    def _open_jobs(self, context: list[Any]) -> list[str]:
        """What the message asked for and no tool was called for yet, as in the task list of a dialogue manager."""
        done: set[str] = set()
        for message in reversed(context):
            if message.role == "user":
                break
            done |= {b.name for b in message.content if isinstance(b, ToolCallBlock)}
        for same in _ONE_JOB:
            if done & same:
                done |= same
        return [name for name in self._jobs if name not in done]

    @staticmethod
    async def _pick(model: LocalModel, said: str, options: list[tuple[str, str]]) -> str:
        tagged = {chr(65 + i): desc for i, (_, desc) in enumerate(options)}
        names = {chr(65 + i): name for i, (name, _) in enumerate(options)}
        return names[await model.choose_one(said, tagged)]

    async def _tell_job(self, model: LocalModel, text: str, before: str, schemas: list[dict[str, Any]]) -> str:
        if (self._waiting or {}).get("tool") == "tell":  # it is saying what to pass on
            return "send"
        form = next(t["function"]["parameters"]["properties"] for t in schemas if t["function"]["name"] == "tell")
        said = f"管家上一句：{before}\n对方现在说：{text}" if before else text
        return await self._pick(model, said, [(job, TELL_JOBS[job][0]) for job in form["action"]["enum"]])

    async def _answer_to_question(self, model: LocalModel, text: str, wanted: list[str]) -> tuple[str, list[str]]:
        """How the butler's own question was answered, and what is to be done.

        Whoever quotes a question, or was just asked it, is most likely answering it, so that is asked first, as a form does that waits for a slot
        (https://legacy-docs-oss.rasa.com/docs/rasa/forms/). Left to the first question alone, 不用，留着 was small talk
        and the reply claimed that the devices were off. What else was ordered in the same message stays.
        """
        model.meant = await model.meaning(f"管家刚问：{model.question}\n对方回：{text}")
        said = f"管家刚问：{model.question}\n对方现在说：{text}（意思是：{model.meant}）"
        tool = model.answering
        options = [(job, what) for job, (_, what) in tool["answers"].items()]
        job = await self._pick(model, said, [*options, ("other", "说的是另外一件事，没有回答这个问题")])
        if job == "other":
            return "unclear", wanted
        if tool["name"] not in wanted:
            wanted = [tool["name"], *(t for t in wanted if t not in tool["instead_of"])]
        return job, wanted

    async def _waiting_schedule(self, model: LocalModel, text: str, before: str, names: list[str]) -> list[str] | None:
        assert self._waiting is not None
        # Without a place of its own 谢谢 was a yes, 32 times of 32, and opened a room to somebody.
        thanks = ("thanks", "只道谢，没说同意也没说不要（谢谢、thanks、terima kasih）")
        if "schedule_save" in names and self._waiting.get("change"):
            pick = await self._pick(
                model,
                f"管家刚才念了要改的设置给对方确认：{before}\n对方现在说：{text}（意思是：{await model.meaning(text)}）",
                [
                    ("save_yes", "同意照刚才念的改（对、好、可以、yes、ok、ya、betul）"),
                    ("save_no", "不改了（不要、算了、不用了、no、tak nak）"),
                    thanks,
                    ("other", "说的是另一件不相干的新事情"),
                ],
            )
            model.decided = _DECIDED.get(pick, "")
            return ["schedule_save"] if model.decided else None
        if "schedule_save" in names and self._waiting.get("missing") == "对方说对不对":
            pick = await self._pick(
                model,
                f"管家刚才念了一条定时给对方确认：{before}\n对方现在说：{text}（意思是：{await model.meaning(text)}）",
                [
                    ("save_yes", "同意刚才念的定时，照这样存下来（对、好、可以、yes、ok、ya、betul）"),
                    ("save_no", "完全不要了、取消刚才念的定时，也没有要改时间或设备（不要、算了、不用了、no、tak nak）"),
                    ("edit", "不对，要修改刚才念的定时（改时间、改设备、改天数，或接下去说新时间或新设备）"),
                    thanks,
                    ("other", "说的是另一件不相干的新事情"),
                ],
            )
            model.decided = _DECIDED.get(pick, "")
            return ["schedule_save"] if model.decided else (["schedule"] if pick == "edit" else None)
        pick = await self._pick(
            model,
            f"管家正在定设备定时，还缺：{self._waiting['missing']}\n管家上一句：{before}\n对方现在说：{text}",
            [
                ("answer", "正在回答上面这个问题（补时间、补房间、确认是哪台设备、或说对/是）"),
                ("drop", DROPPED),
                ("other", "说的是另一件不相干的新事情"),
            ],
        )
        return ["schedule"] if pick == "answer" else ([] if pick == "drop" else None)

    async def _which(self, model: LocalModel, said: str, matters: list[dict[str, Any]], *, off: bool = False) -> list[dict[str, Any]]:
        """Which of these unfinished matters the message is about, or with `off` which are no longer wanted.

        Asked one by one: with several on one list the model took the first or all of them, 3 of 10 right instead of 8.
        """
        chosen = []
        for matter in matters:
            name = f"{_SKILLS.get(matter['tool'], '这件事')}「{open_matters.subject(matter)}」"
            if off:
                options = [("yes", f"不要{name}了，或者全部都不要了"), ("no", f"不要的是别的，没有说到{name}")]
                before = ""
            else:
                options = [("yes", f"{name}：{matter['missing']}"), ("no", "别的：闲聊、道谢")]
                before = f"管家上一句：{matter['question']}\n"
            if await self._pick(model, f"{before}对方现在说：{said}", options) == "yes":
                chosen.append(matter)
        return chosen

    async def _open_matters(
        self, model: LocalModel, text: str, before: str, names: list[str], kinds: list[str]
    ) -> list[str] | None:
        """What to do when something is unfinished; None leaves the message to the first question as ever."""
        jobs = [m for m in self._matters if m["tool"] != "schedule"]
        last = self._matters[-1]  # as on a dialogue stack, what was asked about last is looked at first
        if last["tool"] == "schedule" and ("schedule" in names or "schedule_save" in names):
            self._waiting = last
            wanted = await self._waiting_schedule(model, text, last["question"], names)
            if wanted is not None:
                (self.answered if wanted else self.dropped).append(last)
                return wanted
            if jobs or not last["fresh"]:
                self._waiting = None
        if not jobs:
            return None
        fresh = [m for m in jobs if m["fresh"]]
        waiting = {"tool": fresh[-1]["tool"], "missing": "；".join(m["missing"] for m in fresh)} if fresh else None
        wanted = await model.intents(text, kinds, before, waiting)
        if model.dropping:
            self.dropped = jobs if len(jobs) == 1 else await self._which(model, text, jobs, off=True)
            return wanted
        self.answered = [m for m in jobs if m["tool"] in wanted]
        if not wanted:  # only an hour or a few words: the model says whether they are for one of the matters
            self.answered = (await self._which(model, text, fresh))[-1:]
        if len(self.answered) == 1:
            self._waiting = self.answered[0]
        return wanted or list(dict.fromkeys(m["tool"] for m in self.answered))

    async def _apart(self, model: LocalModel, text: str) -> list[str]:
        """The orders in a message, each in its own words.

        Whether a switch, a timer or a reminder is meant is asked with one answer for the whole message, so of 牛奶, 洗车
        and 开大厅的灯 the lamp was lost, and told as switched on. AgentScope keeps a task list for a message with several
        things in it (its TaskCreate tool). Copied and not reworded: reworded, English came back in Chinese and the
        visitor was reminded of his own visit.
        """
        form = {
            "type": "object",
            "properties": {"件": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": _MOST_CALLS}},
            "required": ["件"],
        }
        system = (
            "对方一句话里交代了几件事。把原话切开，一件一段，按顺序照抄原话的字，不翻译、不改写、不漏掉。"
            "每一段都要有要做的事，时间跟着它的事走。同一件事里的几样东西不拆开。改口了只留最后的意思。其实只有一件就写一段。"
        )
        shown = [m for said, cut in _CUT for m in ({"role": "user", "content": said}, {"role": "assistant", "content": json.dumps({"件": cut}, ensure_ascii=False)})]
        parts = model.fill([{"role": "system", "content": system}, *shown, {"role": "user", "content": text}], form).get("件") or []
        return list(dict.fromkeys(part.strip() for part in parts if part.strip()))

    async def _second_look(self, model: LocalModel, text: str, wanted: list[str], available: list[str]) -> list[str]:
        """Two kinds the one-letter question mixes up or holds in one line, asked again with only that difference to decide."""
        # Asking somebody now was taken for looking up what somebody said: both are about that person.
        if wanted == ["where"] and "tell" in available:
            options = [
                ("where", "想知道某人现在在哪里、在不在家、回来了没有（管家自己看得到位置）"),
                ("tell", "叫管家去问某人一件事，要那个人自己回答（几点吃饭、要不要、什么时候）"),
            ]
            return [await self._pick(model, text, options)]
        if wanted in (["history"], ["memory"], ["calendar"], []) and "history" in available and "tell" in available:
            options = [("tell", "要管家现在发信息给某个家人（问他或告诉他），等他回答"), ("keep", "其他：对方没有叫管家去问别人")]
            if await self._pick(model, text, options) == "tell":
                return ["tell"]
        if "file" in wanted and "profile" in available and (self._waiting or {}).get("tool") != "file":
            options = [
                ("file", "找、发、存、删一份文件或证件（护照、身份证、保单、单据、说明书），或问里面写了什么"),
                ("profile", "问家里人叫什么、怎么联络：全名、小名、电话号码、住哪一间"),
            ]
            if await self._pick(model, text, options) == "profile":
                wanted = ["profile" if name == "file" else name for name in wanted]
        # 把我改成主人 went to "names": what somebody is in this home is a permission.
        if "names" in wanted and "allow" in available:
            options = [("names", "叫法：以后怎么叫人、怎么叫设备，或自己住哪一间房"), ("allow", "权限：改某人在家里的身份等级（主人、家人、保安），关系到能管什么")]
            if await self._pick(model, text, options) == "allow":
                return ["allow" if name == "names" else name for name in wanted]
        # A visit at an hour is also a calendar entry to the first question, though one thing was ordered.
        if {"guest", "calendar"} <= set(wanted):
            options = [("guest", "只要登记访客给门口守卫"), ("both", "除了登记访客，对方还另外说要记进日历")]
            if await self._pick(model, text, options) == "guest":
                return [name for name in wanted if name != "calendar"]
        return wanted

    async def _route_device_intents(
        self, model: LocalModel, text: str, wanted: list[str], sched_names: list[str], available: list[str]
    ) -> list[str]:
        if any(t in ("home", "home_look") for t in wanted):
            # What a device can do is a question too: 有什么模式可以选 was taken for an order. With the hour first in the
            # list, 关灯带 was taken for a timer and the hour was asked for: 40 of 51 orders right, 51 this way.
            options = [
                ("home", "控制或设定设备：开关、调亮调暗，或报出目标数值（温度几度、风速几档、什么模式）"),
                ("home_look", "只是问设备：现在开着吗、停了没、现在是多少、有什么模式和功能、能不能调"),
            ]
            if "tell" in available and "tell" not in wanted:  # already known: offered again, it swallowed the switching
                options.append(("tell", _TELL_ANOTHER))
            options.append(("schedule", "新定一条定时（由管家到时候自动开、关或调设备，不是叫别人去做；说了几点/今晚/明天/每天/每周/过多久/at/in/every/tomorrow/pukul/malam ini/esok/setiap）"))
            if "schedule_manage" in available:
                manage_desc = (
                    "操作已有的定时（对方明确说查看有哪些/有什么定时、改某条的时间、暂停、恢复或取消某条定时，不是新定一条）"
                    if sched_names
                    else "查有哪些自动定时或什么会自己开关（scheduled、automatically、by itself）"
                )
                options.append(("schedule_manage", manage_desc))
            if "reminder" in wanted:
                options.append(("reminder", "提醒人记事：到时间发消息提醒某人记住去做一件事"))
            picked = await self._pick(model, text, options)
            if picked in ("schedule", "schedule_manage", "reminder", "tell"):
                return [picked, *(t for t in wanted if t not in ("home", "home_look", "reminder", "calendar"))]
            return list(dict.fromkeys([picked, *(t for t in wanted if t not in ("home", "home_look"))]))
        if "reminder" in wanted:
            options = [
                ("reminder", "人的提醒：到时间发消息提醒某人记住一件事（或查看、修改、取消提醒）"),
                ("schedule", "新定设备定时：到了时间管家自动去开、关或调设备"),
            ]
            if "tell" in available and "tell" not in wanted:
                options.append(("tell", _TELL_ANOTHER))
            if "schedule_manage" in available:
                options.append((
                    "schedule_manage",
                    "操作已有的定时（查看有哪些/有什么定时、改时间、暂停、恢复、取消）"
                    if sched_names
                    else "查看有哪些自动定时或什么会自己开关（scheduled、automatically、by itself）",
                ))
            picked = await self._pick(model, text, options)
            if picked == "schedule_manage":  # 我有什么提醒 fits both; each tool shows its own real entries, so both are offered
                return [*wanted, picked]
            return [picked if t == "reminder" else t for t in wanted]
        if "calendar" in wanted and "schedule" in available:
            options = [
                ("calendar", "日历里的行程、约会、活动（人要去参加的事）"),
                ("schedule", "新定一条设备定时：说了具体时间和动作（每天/每周/几点/at/every/pukul），到时管家自动开、关或调设备"),
            ]
            if sched_names and "schedule_manage" in available:
                options.append(("schedule_manage", "查看、改时间、暂停、恢复或取消一条已经定好的设备定时，不是新定一条（schedule、jadual）"))
            picked = await self._pick(model, text, options)
            return [picked if t == "calendar" else t for t in wanted]
        return wanted

    async def on_reasoning(self, agent: Agent, input_kwargs: dict, next_handler: Callable[..., AsyncGenerator]) -> AsyncGenerator:
        context = agent.state.context
        self.chatting = self.heard = False
        self._asking_abilities = False
        agent.model.most_calls = _MOST_CALLS
        self._answering = False
        if context and context[-1].role == "user":  # nothing done yet; afterwards the model is free to go on or answer
            schemas = await agent.toolkit.get_tool_schemas()
            names = [t["function"]["name"] for t in schemas]
            before = agent.model.question or _said_last(context)
            text = context[-1].get_text_content() or ""
            agent.model.answered = agent.model.resumed = agent.model.decided = ""
            kinds = [n for n in names if n in INTENTS or n in agent.model.about]
            wanted = await self._open_matters(agent.model, text, before, names, kinds) if self._matters else None
            # A draft waits aside while the message is about something else, so a new timer does not take it up.
            if any(m["tool"] == "schedule" for m in self._matters) and not any(
                m["tool"] == "schedule" for m in self.answered
            ) and not (self._waiting and self._waiting["tool"] == "schedule"):
                self._entries.pop(_DRAFTS, None)
                self._entries.pop(_PENDING_SCHEDULE, None)
            if self.answered:
                agent.model.resumed = "；".join(open_matters.label(m, _SKILLS.get(m["tool"], "这件事")) for m in self.answered)
            from_matter = bool(self._matters) and (wanted is not None)
            if wanted is None:
                waiting = self._waiting
                if waiting and not waiting.get("change"):
                    waiting = {"tool": waiting["tool"], "missing": waiting["missing"]}
                else:
                    waiting = None
                wanted = await agent.model.intents(text, kinds, before, waiting)
                if before and waiting is None and wanted == ["tell"] and await agent.model.said_to_the_butler(text, kinds):
                    wanted = []
                if before and not agent.model.question and not getattr(agent.model, "asking_abilities", False):
                    nothing = not wanted or (waiting is None and await agent.model.only_thanks(text, kinds, before))
                    if nothing and await agent.model.only_heard(text, before):
                        wanted, self.heard = [], True
                        context[-1].metadata[_HEARD] = True
            timer = from_matter and self._waiting is not None and self._waiting["tool"] == "schedule"
            if not timer:
                waiting_for = (self._waiting or {}).get("tool")  # its answer, tomorrow 3pm, has only a time and looks like a timer
                if wanted and waiting_for not in ("home", "home_look", *wanted):
                    apart = await self._apart(agent.model, text) if len(wanted) > 1 and not self.answered and not agent.model.question else []
                    timers = self._schedule_names(schemas)

                    async def routed(said: str, asked: list[str]) -> list[str]:
                        return await self._route_device_intents(agent.model, said, asked, timers, names) if "schedule" in names else asked

                    if len(apart) > 1:
                        words: dict[str, list[str]] = {}
                        for part in apart:
                            if not (asked := await agent.model.just_intents(part, kinds)):
                                continue
                            for name in await self._second_look(agent.model, part, await routed(part, asked), names):
                                words.setdefault(name, []).append(part)
                        if "home_look" in words and "home" in words:
                            # 开着的话关掉 hangs on what the look brings; not seeing it, it switched on lamps that were off.
                            words["home_look"] += words.pop("home")
                        if len(words) > 1:
                            self._orders, wanted = [(name, "；".join(said)) for name, said in words.items()], list(words)
                        elif words:
                            wanted = list(words)
                    else:
                        wanted = await routed(text, wanted)
                checked = wanted if self.answered else await self._second_look(agent.model, text, wanted, names)
                if checked != wanted:
                    if len(checked) == len(self._orders):  # one kind for another
                        self._orders = [(name, said) for name, (_, said) in zip(checked, self._orders)]
                    self._orders = [(name, said) for name, said in self._orders if name in checked]
                    wanted = checked
                agent.model.orders, agent.model.last_intents = len(wanted), wanted
                if agent.model.question:
                    agent.model.answered, wanted = await self._answer_to_question(agent.model, text, wanted)
                    agent.model.orders, agent.model.last_intents = len(wanted), wanted
            else:
                agent.model.orders, agent.model.last_intents = len(wanted), wanted
            agent.model.orders = max(agent.model.orders, len(self.answered))
            agent.model.tell_job = await self._tell_job(agent.model, text, before, schemas) if "tell" in wanted else ""
            agent.model.right = await self._pick(agent.model, text, list(RIGHTS.items())) if wanted == ["allow"] and agent.model.orders == 1 else ""
            self._jobs = list(wanted)
            if len(self._orders) > 1:
                self._jobs = []
                agent.react_config.max_iters += len(self._orders)
                self._offered, self._message = list(wanted), text
                input_kwargs["tool_choice"] = await self._next_order(agent, schemas)
            elif wanted:
                # Only the forms for what was asked: with more on offer 关灯带 became 关灯.
                offered = list(wanted)
                if "schedule" in offered and "schedule_save" in offered:
                    offered = [n for n in offered if n != "schedule_save"]
                self._offered = [*offered, "schedule"] if "schedule_save" in offered and "schedule" in names and "schedule" not in offered else offered
                if "home_look" in offered and "home" in names and "home" not in offered:
                    # 温度22度，风速2号 may start with a look; with nothing to switch with, the answer claimed it was done
                    self._offered = [*self._offered, "home"]
                input_kwargs["tool_choice"] = ToolChoice(mode="required", tools=offered)
            else:  # just talking: nothing to look up or keep
                self.chatting = True
                self._asking_abilities = bool(getattr(agent.model, "asking_abilities", False))
                self._offered = [n for n in ("cannot",) if n in names]
                input_kwargs["tool_choice"] = ToolChoice(mode="auto", tools=self._offered)
        elif self._order:
            calls = self._calls_since(context)
            refused = len(calls) > len(self._trace.tool_calls)  # by AgentScope, for the way it was filled in
            last = self._trace.tool_calls[-1] if self._trace.tool_calls else None
            if not self._tried and (refused or last and _may_go_on(last)):
                self._tried = True
                next_ones = [self._order[0], *(["home"] if self._order[0] == "home_look" and not refused else [])]
                input_kwargs["tool_choice"] = ToolChoice(mode="required" if refused else "auto", tools=next_ones)
            elif self._orders:
                self._earlier = calls
                input_kwargs["tool_choice"] = await self._next_order(agent, await agent.toolkit.get_tool_schemas())
            else:
                self._answering = True
        elif left := self._open_jobs(context):
            # After 九点提醒我打给她 it called nothing for 跟我妈说我晚点回 and answered that it would pass it on.
            input_kwargs["tool_choice"] = ToolChoice(mode="required", tools=left)
            agent.model.most_calls = len(left)  # with room for 8 it told one message to every member of the family in turn
        elif self._offered:  # with everything on offer again, 我等下要去开会 went on to switch the lights off
            input_kwargs["tool_choice"] = ToolChoice(mode="auto", tools=self._offered)
            self._answering = self._settled(context)
        agent.model.chatting = self.chatting
        async for event in next_handler(**input_kwargs):
            yield event

    @property
    def order(self) -> str:
        """The words of the one being done, of several in the message."""
        return self._order[1] if self._order else ""

    @staticmethod
    def _calls_since(context: list[Any]) -> set[str]:
        """The calls of this turn."""
        made: set[str] = set()
        for message in reversed(context):
            if message.role == "user":
                break
            made |= {block.id for block in message.content if isinstance(block, ToolCallBlock)}
        return made

    async def _next_order(self, agent: Agent, schemas: list[dict[str, Any]]) -> ToolChoice:
        """Takes the next thing off the list. What becomes of it is written down by the tool, not ticked off by the model."""
        self._order, self._tried = self._orders.pop(0), False
        name, words = self._order
        agent.model.tell_job = await self._tell_job(agent.model, words, "", schemas) if name == "tell" else ""
        agent.model.right = await self._pick(agent.model, words, list(RIGHTS.items())) if name == "allow" else ""
        self._leans = name != "tell" or agent.model.tell_job != "send" or await self._pick(
            agent.model,
            f"对方说：{self._message}\n其中叫管家带话的是这一段：{words}\n要带给那个人的内容是什么？",
            [
                ("here", "这一段里就讲了内容"),
                ("before", "把前面讲的那件事告诉那个人（说一声、讲一下）"),
                ("not yet", "内容还没讲，要等管家问他（带句话、说点事、一件事）"),
            ],
        ) != "not yet"
        return ToolChoice(mode="required", tools=[name])

    def _for_this_order(self, messages: list[Any]) -> list[Any]:
        """The conversation with only this order in it, said last, after the message it is from.

        Beside what the ones before had brought, a reminder for the person asking went to somebody else, three times
        over. With the words to pass on still to come, there is nothing to look for in the rest of the message: of
        提醒我交水费，还有我要你带句话给小芳 she was sent 提醒我交水费.
        """
        last = max(i for i, m in enumerate(messages) if m.role == "user")
        whole = [messages[last], AssistantMsg("Butler", "这里有几件事，我一件一件办。")] if self._leans else []
        shown = [*messages[:last], *whole, UserMsg(messages[last].name, self._order[1])]
        for message in messages[last + 1:]:
            if own := [block for block in message.content if getattr(block, "id", None) not in self._earlier]:
                shown.append(message.model_copy(update={"content": own}))
        return shown

    def _settled(self, context: list[Any]) -> bool:
        """Every call of this turn ran and nothing asks for another one, so only the answer is left."""
        made = 0
        for message in reversed(context):
            if message.role == "user":
                break
            made += sum(isinstance(block, ToolCallBlock) for block in message.content)
        # A call that AgentScope refused never reached a tool: the model has to see that and fill it in again.
        return self._trace is not None and made == len(self._trace.tool_calls)

    @staticmethod
    def _titles(model: Any, about: str | None = None) -> str:
        """`about`: only those who come up in it. Given all of them, the state of a cooler came with 老爷和夫人都在客厅."""
        address = f"称呼对方「{model.address}」。" if model.address else ""
        there = None if about is None else model.veil.over(model.by_person(about))
        family = "、".join(pair for pair in model.family.split("、") if pair and (there is None or pair.partition("＝")[2] in there))
        return address + (f"提到家里人只用尊称，不说名字，也不照对方的叫法：{family}。" if family else "")

    async def _language(self, model: Any, said: str) -> str:
        """Which language to answer in, for a page that does not show the message itself."""
        if model.veil.mostly_chinese(said):
            return _IN_CHINESE
        options = [("English", "English"), ("Bahasa Melayu", "Bahasa Melayu"), ("", "别的语言")]
        picked = await self._pick(model, f"这句话主要是什么语言（名字不算）：{said}", options)
        return f"整段回复只用 {picked}。" if picked else f"用这句话的语言回：{said}"

    def _page(self, agent: Agent, language: str) -> tuple[list[Any], list[str] | None]:
        """What the answer is written from. The list: what the code puts back for {1}, {2}, with the person's title in front."""
        said = next(m for m in reversed(agent.state.context) if m.role == "user").get_text_content()
        skills = "、".join(dict.fromkeys(_SKILLS[n] for n in self._skills if n in _SKILLS))
        calls = self._trace.tool_calls
        # A first try that only showed what there is to choose from is nothing that happened, once the choice was made.
        told = [
            c for n, c in enumerate(calls)
            if not ("再调用一次" in str(c["result"]) and any(later["tool"] == c["tool"] for later in calls[n + 1:]))
        ]
        happened = "\n".join(_entry(c["tool"], c["args"], c["result"]) for c in told)
        if len(told) == 1 and (words := getattr(self.tools, "say_here", "")):
            # Asked for the result, it reported 已转达给全家 to the very people it was to speak to.
            words = agent.model.by_person(words)
            return [
                SystemMsg(
                    "system",
                    f"你是 Butler，这个家的 AI 管家，正在家庭群里对全家说话。{_CHARACTER}\n{self._caller}要你对大家说一件事，内容在下面。"
                    f"你直接开口对大家说：是祝福就祝大家，是问题就问大家，是消息就告诉大家。一句话，不加别的内容，不说是谁叫你说的。\n{language}",
                ),
                UserMsg(self._caller, f"要对大家说的：{words}"),
            ], None
        looked = all(_is_look(c["tool"], c["args"]) for c in self._trace.tool_calls)
        if looked:
            happened += "\n以上只是查看，什么都没有改，也没有发出去。"
        address = self._titles(agent.model, f"{said}\n{happened}")
        for label, title in agent.model.labels.items():
            happened = happened.replace(label, title)
        happened = agent.model.by_person(happened)
        happened = happened.replace("对方自己", self._caller).replace("对方", self._caller)  # alone on the page it read like somebody else
        called = f"称呼对方「{agent.model.address}」。" if agent.model.address else ""  # the others already stand there by title
        if not looked:
            undone = [_SKILLS.get(c["tool"], "这件事") for c in told if not _is_look(c["tool"], c["args"]) and not _finished(c["result"])]
            if undone:
                happened += f"\n以上有 {len(undone)} 件还没有办好：{'、'.join(undone)}。这几件不可以说已经办了。"
            # Beside the note, what was wished for was told as done, in 9 of 20 long conversations. So the model gets the
            # note alone and only says it nicely, as Rasa's rephraser does with an answer that is already decided.
            # https://rasa.com/docs/reference/primitives/contextual-response-rephraser/
            names = None
            if language != _IN_CHINESE:
                # Told to use only Malay and to say 二少爷, it began Hai and wrote hai until the limit, or went on in
                # Chinese. So the code says the title, and those of the others stand here as marks, as in _in_their_language.
                happened = agent.model.veil.over(happened)
                names = [title for title in agent.model.veil.titles if title in happened]
                for number, title in enumerate(names, 1):
                    happened = happened.replace(title, f"{{{number}}}")
                called = ""
                language = f"不用打招呼，也不用称呼对方。{language}"
                if names:
                    language += f"{'、'.join(f'{{{number}}}' for number in range(1, len(names) + 1))} 是人名，照原样写。"
            return [
                SystemMsg(
                    "system",
                    f"你是 Butler，这个家的 AI 管家，正在 WhatsApp 里回{self._caller}的话。{called}{_MANNER}\n"
                    "把「实际发生的事」告诉他：办好的、没办成的、还缺什么要问的。一两句，自然一点。只说里面有的，说完就停，不要问还要不要帮别的忙。\n"
                    f"管家会的只有：{skills}。\n{language}",
                ),
                UserMsg(self._caller, f"实际发生的事：\n{happened}"),
            ], names
        return [
            SystemMsg(
                "system",
                f"你是 Butler，这个家的 AI 管家，正在 WhatsApp 里回{self._caller}的话。{address}\n"
                "照「实际发生的事」说结果：办好的、没办成的、还缺什么要问的。一两句，自然一点。\n"
                f"管家会的只有：{skills}。\n用对方那句话的语言回。\n实际发生的事：\n{happened}",
            ),
            UserMsg(self._caller, said),
        ], None

    async def on_model_call(self, agent: Agent, input_kwargs: dict, next_handler: Callable[..., Any]) -> Any:
        if self._order and not self._answering:
            response = await next_handler(**{**input_kwargs, "messages": self._for_this_order(input_kwargs["messages"])})
            if any(isinstance(block, ToolCallBlock) for block in response.content):
                return response
            if self._orders:  # nothing more to do for this one
                self._earlier = self._calls_since(agent.state.context)
                choice = await self._next_order(agent, input_kwargs["tools"])
                return await next_handler(**{**input_kwargs, "tool_choice": choice, "messages": self._for_this_order(input_kwargs["messages"])})
            self._answering = True
        if not self._answering:
            return await next_handler(**input_kwargs)
        if not self._order and any(map(_may_go_on, self._trace.tool_calls)):
            response = await next_handler(**input_kwargs)  # the next call is filled in with all it knows, as ever
            if any(isinstance(block, ToolCallBlock) for block in response.content):
                return response
        model = agent.model
        # The training sample stays the whole turn, not the page the answer was written from.
        whole = _answers_as_calls(await model.formatter.format(input_kwargs["messages"]))
        offered = [t for t in input_kwargs["tools"] if t["function"]["name"] in self._offered]
        said = next(m for m in reversed(agent.state.context) if m.role == "user").get_text_content() or ""
        page, names = self._page(agent, await self._language(model, said))
        response = await next_handler(**{**input_kwargs, "messages": page, "tools": [], "tool_choice": None})
        if names is not None:
            for block in (b for b in response.content if isinstance(b, TextBlock)):
                for number, title in enumerate(names, 1):
                    block.text = block.text.replace(f"{{{number}}}", title)
                block.text = ", ".join(filter(None, [model.address, block.text.strip()]))
        forms, _ = model._format_tools(offered, None)
        model.last_request = ([*(forms or []), _reply_tool(model.address, chatting=self.chatting)], whole, response.content)
        return response

    async def on_system_prompt(self, agent: Agent, current_prompt: str) -> str:
        # Only for talking: full instructions + device context made small talk offer devices and invent promises.
        if not self.chatting:
            return current_prompt
        if self._asking_abilities:
            return (
                f"你是 Butler，这个家的 AI 管家，是 WhatsApp 里的一个程序，没有身体，不能出门。现在{self._caller}在问你会做什么。\n"
                f"{self._abilities}\n"
                "照上面用几句简短的话实话回答，没写上的不会就不要答应。"
            )
        address = self._titles(agent.model)
        # Not told where it was, it answered 祝大家圣诞快乐 with 大家都收到了您的祝福, and nobody had been wished anything.
        place = f"你们正在家庭群里，你说的这句话全家都看得到；{self._caller}要你对大家说什么，你就直接对大家说出来。" if self.in_the_group else ""
        # As small talk an OK was answered 那您现在想聊点什么. The first half stays for both: without it 好 after a shopping
        # list was answered 已为您下单，稍后会有人送货上门.
        now = (
            f"现在{self._caller}听到了你上一句，或向你道谢，这件事到这里就结束了，什么都不要做、不要提议。用对方的语言回一句，十个字以内，不要说办了什么，不要问问题。"
            if self.heard
            else f"现在{self._caller}在聊天，不是要你办事，什么都不要做、不要提议。顺着对方的心情用对方的语言回一两句，三十个字以内，不要问要不要帮忙。"
        )
        return (
            f"你是 Butler，这个家的 AI 管家，是 WhatsApp 里的一个程序，没有身体，不能出门，也不能替人联系外面或答应还没办的事。{address}{_CHARACTER}{place}{now}"
            "要是要你办别的事，就用 cannot。"
        )


def _said_last(context: list[Any]) -> str:
    """What the butler said last about anything: 好的 and 谢谢 leave the conversation where it was.

    After 谁可以开我房间 - 有小芳 - 好的 - 收到 the message 不给她用了 was read beside 收到, and the shopping list was asked to
    remove something.
    """
    for place in range(len(context) - 1, -1, -1):
        message = context[place]
        if message.role != "assistant" or not (text := message.get_text_content()):
            continue
        if not (place and context[place - 1].role == "user" and context[place - 1].metadata.get(_HEARD)):
            return text
    return ""


def _abilities(tools: list[dict[str, Any]]) -> str:
    """Told only that it is the butler, the model played a human one: 我去换西装, 已经帮您联系客服."""
    return f"你会做的事：{'；'.join(INTENTS[t['name']] for t in tools if t['name'] in INTENTS and t['name'] != 'cannot')}。别的事你还不会。"


class ButlerAgent(Agent):
    async def compress_context(self, context_config: Any = None, instructions: Any = None) -> None:
        """Drop the oldest turns when the conversation gets long, as AgentScope 1.0's truncated formatter does.

        AgentScope calls this before every model call and would let the model summarise. The 4B model's
        summaries lost entries, or failed and took the question being answered with them. What matters is in
        the calendar, reminders and lists anyway.
        """
        context = self.state.context
        if await self.model.count_tokens(context, None) <= _FULL_TOKENS:
            return
        while await self.model.count_tokens(context, None) > _KEEP_TOKENS:
            later_turns = [i for i, message in enumerate(context) if message.role == "user" and i > 0]
            if not later_turns:  # the turn being answered always stays
                return
            del context[: later_turns[0]]


@dataclass
class Session:
    state: AgentState
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)


class SessionStore:
    """One saved conversation per chat and person, so a restart does not lose the thread."""

    def __init__(self, db_path: str) -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        with self._lock, self._conn:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS agent_sessions (chat_id TEXT, caller TEXT, state TEXT NOT NULL,"
                " entries TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (chat_id, caller))"
            )

    def load(self, chat_id: str, caller: str) -> Session:
        with self._lock:
            row = self._conn.execute(
                "SELECT state, entries FROM agent_sessions WHERE chat_id = ? AND caller = ?", (chat_id, caller)
            ).fetchone()
        if row is None:
            return Session(AgentState())
        return Session(AgentState.model_validate_json(row[0]), json.loads(row[1]))

    def save(self, chat_id: str, caller: str, session: Session) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO agent_sessions VALUES (?, ?, ?, ?, ?)",
                (chat_id, caller, session.state.model_dump_json(), json.dumps(session.entries, ensure_ascii=False), time.time()),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class AgentScopeController:
    """Same entry point as the old core: run(message) -> RunTrace."""

    def __init__(
        self,
        config: ButlerConfig,
        sandbox: Any,
        sessions: SessionStore,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.sandbox = sandbox
        self.sessions = sessions
        self._now_fn = now_fn or (lambda: datetime.now(ZoneInfo(TIMEZONE)))
        self._turn: asyncio.Lock | None = None
        second = None
        if config.fallback_url and config.fallback_model:
            second = SecondModel(config.fallback_url, config.fallback_key, config.fallback_model)
        self._model = LocalModel(
            model=config.model, base_url=config.base_url, num_ctx=CONTEXT_TOKENS, keep_alive=config.keep_alive, second=second
        )
        self.tools = ButlerTools(sandbox, self._now_fn, TimeReader(self._model.fill), fill=self._model.fill)
        self._model.spaced = lambda text: spaced(self.sandbox, text)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="agentscope", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        if not self._thread.is_alive():
            self._loop.close()
        self.sessions.close()

    def run(
        self,
        goal: str,
        now_str: str | None = None,
        caller: str | None = None,
        chat_type: str | None = None,
    ) -> RunTrace:
        if caller is not None:
            self.sandbox.caller = caller
        if chat_type is not None:
            self.sandbox.chat_type = chat_type
        self.sandbox.current_goal = goal
        job = asyncio.run_coroutine_threadsafe(self._answer(goal, self.sandbox.chat_id, self.sandbox.caller), self._loop)
        return job.result(timeout=_REPLY_TIMEOUT_S)

    async def _answer(self, goal: str, chat_id: str, caller: str) -> RunTrace:
        started = time.monotonic()
        self._turn = self._turn or asyncio.Lock()
        async with self._turn:
            session = self.sessions.load(chat_id, caller)
            trace = RunTrace(mode="agentscope", goal=goal, status="final_answer", final_output="")
            agent = self._agent(session, caller, trace)
            earlier = {message.id for message in session.state.context}
            self._model.last_request = self._model.last_intents = None
            self._model.orders = 0
            self._model.asking_abilities = False
            reply = await agent.reply(UserMsg(caller, goal))
            session.state = agent.state
            trace.final_output = (reply.get_text_content() or "").strip()
            if exact := "\n".join(filter(None, [self._exact_schedule_reply(trace), self._card(trace)])):
                if all(tc["tool"] in ("schedule", "schedule_save", "schedule_manage", "allow", "notice", "where", "profile") for tc in trace.tool_calls) or all(
                    tc["tool"] == "file" for tc in trace.tool_calls
                ):
                    trace.final_output = exact
                    self._replace_last_assistant_text(session.state, exact)
                elif exact not in trace.final_output:
                    trace.final_output = f"{trace.final_output}\n{exact}" if trace.final_output else exact
                    self._replace_last_assistant_text(session.state, trace.final_output)
            if not any(tc["tool"] == "profile" for tc in trace.tool_calls):
                hidden = self._model.veil.over(trace.final_output)  # rooms and files are named after people too
                if hidden != trace.final_output:
                    trace.final_output = hidden
                    self._replace_last_assistant_text(session.state, hidden)
            self._close_turn(session, trace, self._middleware, [m.id for m in session.state.context if m.id not in earlier])
            self.sessions.save(chat_id, caller, session)
            if self._model.last_request:  # the last call holds the whole turn
                trace.sample = {"intent": " ".join(self._model.last_intents or []), **_training_sample(*self._model.last_request)}
            trace.total_prompt_tokens = reply.usage.input_tokens if reply.usage else 0
            trace.total_latency_ms = (time.monotonic() - started) * 1000
        return trace

    @staticmethod
    def _forget(session: Session, gone: list[dict[str, Any]]) -> None:
        """Takes what was said about matters that are off out of the conversation, as a cancelled flow gives up its slots.
        Otherwise the model took the reminder up again from there at the next 晚上八点."""
        turns, lines = {i for m in gone for i in m.get("turns", ())}, {m["line"] for m in gone if m.get("line")}
        session.state.context = [message for message in session.state.context if message.id not in turns]
        for message in session.state.context:
            if message.role == "assistant" and lines:
                message.content = [b for b in message.content if getattr(b, "text", None) not in lines]

    def _in_their_language(self, goal: str, line: str) -> str:
        if self._model.veil.mostly_chinese(goal):
            return line
        # Without naming the language first it repeated or answered the person's question in 14 of 24 lines.
        form = {"type": "object", "properties": {"语言": {"type": "string"}, "译文": {"type": "string"}}, "required": ["语言", "译文"]}
        system = "先写出对方那句话是什么语言，再把管家的话翻成那种语言。只翻管家的话，不要回答也不要重复对方的话。"
        # Titles and quoted names go in as marks, as translation services keep what must not be translated: asked to
        # copy them, it still made Young Master of 二少爷 and Kantor of 「公司」.
        # https://developers.deepl.com/docs/learning-how-tos/examples-and-guides/placeholder-tags
        keep = list(dict.fromkeys(re.findall("|".join(["「[^」]*」", *map(re.escape, self._model.veil.titles)]), line)))
        marked = line
        for number, name in enumerate(keep, 1):
            marked = marked.replace(name, f"{{{number}}}")
        if marks := [f"{{{number}}}" for number in range(1, len(keep) + 1)]:
            # Only the marks there are: told of {2} where one name stood, it made up a second person.
            # Without 其他的字都要翻 10 of 18 lines came back in Chinese, marks and all.
            system += f"{'、'.join(marks)} 是名字，原样留着，其他的字都要翻。"
        said = f"对方那句话：{goal}\n管家的话：{marked}"
        told = self._model.fill([{"role": "system", "content": system}, {"role": "user", "content": said}], form).get("译文") or ""
        if not told or sorted(set(re.findall(r"\{\d+\}", told))) != sorted(marks):
            return line
        for number, name in enumerate(keep, 1):
            told = told.replace(f"{{{number}}}", name)
        return told

    def _close_turn(self, session: Session, trace: RunTrace, turn: IntentMiddleware, messages: list[str]) -> None:
        """Which matters are still open after this message, and the one to bring back. `messages`: the ids of this turn."""
        now, calls = self._now_fn(), trace.tool_calls
        held = turn._matters
        for matter in held if calls else ():  # a word in between is no other matter
            matter["fresh"] = False
        drafts, pending = session.entries.pop(_DRAFTS, None), session.entries.pop(_PENDING_SCHEDULE, None)
        gone = list(turn.dropped)
        for call in calls:
            name, args, result = call["tool"], call["args"], call["result"]
            if name == "schedule_save" and args.get("answer") != "要改":
                gone += [m for m in held if m["tool"] == "schedule"]
            if result.get("missing") or result.get("read_back"):
                continue
            done = open_matters.take([m for m in turn.answered if m not in gone], name, args)
            gone += [done] if done else [m for m in held if open_matters.same_thing(m, name, args)]
        asking: list[dict[str, Any]] = []
        for number, call in enumerate(calls):
            name, args, result = call["tool"], call["args"], call["result"]
            read_back, missing = result.get("read_back"), result.get("missing")
            if not (read_back or missing):
                continue
            if "再调用一次" in str(result) and any(later["tool"] == name for later in calls[number + 1:]):
                continue
            tool = "schedule" if read_back else name
            matter = {"tool": tool, "missing": "对方说对不对" if read_back else missing, "args": args}
            if read_back:
                matter |= {"read_back": read_back, "change": name == "allow"}
            old = [m for m in held if m["tool"] == tool and (tool == "schedule" or m in turn.answered or open_matters.same_thing(m, name, args))]
            gone += old[:1]
            matter |= {key: old[0][key] for key in ("turns", "line") if old and old[0].get(key)}
            asking.append(matter)
        kept = [m for m in held if m not in gone]
        if len(asking) == 1 and all(c["result"].get("missing") or c["result"].get("read_back") for c in calls):
            asking[0]["turns"] = [*(asking[0].get("turns") or ()), *messages]  # nothing else was done in it
        for matter in asking:
            if matter["tool"] == "schedule":  # one set of drafts, so one matter of timers
                kept = [m for m in kept if m["tool"] != "schedule"]
                matter |= {"drafts": drafts, "pending": pending}
            kept.append({**matter, "at": now.isoformat(), "fresh": True, "reminded": False, "question": trace.final_output})
        if turn.dropped and not calls:
            names = "、".join(f"{_SKILLS.get(m['tool'], '这件事')}「{open_matters.subject(m)}」" for m in turn.dropped)
            trace.final_output = self._in_their_language(trace.goal, f"好的，{names}不办了。")
            self._replace_last_assistant_text(session.state, trace.final_output)
        if (calls or turn.dropped) and not asking:
            waiting = [m for m in kept if not m["reminded"] and m in held and not any(open_matters.take([m], c["tool"], c["args"]) for c in calls)]
            if waiting:
                matter = waiting[-1]
                line = self._in_their_language(trace.goal, open_matters.reminder_line(matter, _SKILLS.get(matter["tool"], "这件事")))
                trace.final_output = f"{trace.final_output}\n{line}".strip()
                last = next(message for message in reversed(session.state.context) if message.role == "assistant")
                last.content = [*last.content, TextBlock(text=line)]
                matter |= {"at": now.isoformat(), "fresh": True, "reminded": True, "question": trace.final_output, "line": line}
                kept.remove(matter)
                kept.append(matter)
        self._forget(session, turn.dropped)
        session.entries[open_matters.OPEN] = kept
        for matter in kept:  # the form for a yes is offered while something read back waits
            for key, saved in ((_DRAFTS, "drafts"), (_PENDING_SCHEDULE, "pending")):
                if matter.get(saved):
                    session.entries[key] = matter[saved]

    def _exact_schedule_reply(self, trace: RunTrace) -> str:
        """Exact time, days and devices so the 4B model cannot paraphrase or repeat an old draft."""
        prefix = f"{self._model.address}，" if self._model.address else ""
        for tc in reversed(trace.tool_calls):
            name, res = tc["tool"], tc["result"]
            if name == "schedule":
                if res.get("read_back"):
                    return f"{prefix}还没有存，请确认对不对：{res['read_back']}"
                return ""
            if name == "file" and res.get("waiting"):  # worded by the model: 已确认可以发送给你, and nobody had agreed
                return f"{prefix}{res['waiting']}。"
            if name == "allow" and res.get("read_back"):
                return f"{prefix}还没有改，请确认对不对：{res['read_back']}"
            if name == "allow" and res.get("ok") and res.get("did"):  # worded by the model, it named the wrong person
                return f"{prefix}{res['did']}。"
            if name == "allow" and res.get("now"):
                return self._in_their_language(trace.goal, f"{prefix}{res['now']}。")
            if name == "notice" and res.get("notices"):
                return f"{prefix}{res['notices']}"
            if name == "schedule_save":
                if res.get("answered"):
                    return f"{prefix}{res['answered']}"
                if res.get("saved"):
                    err = f"（{res['error']}）" if res.get("error") else ""
                    return f"{prefix}已经存好了：{'；'.join(res['saved'])}{err}"
                return ""
            if name == "schedule_manage" and res.get("ok"):
                schedules = res.get("schedules")
                if isinstance(schedules, list):
                    verb = {"change_time": "已经改好了", "pause": "已经暂停了", "resume": "已经恢复了", "cancel": "已经取消了"}.get(res.get("did"))
                    if verb:
                        return f"{prefix}{verb}：{'；'.join(schedules)}"
                    items = "；".join(f"{s['what']}（{s['now']}）" for s in schedules)
                    return f"{prefix}现在有的定时：{items}"
                return ""
        return ""

    def _card(self, trace: RunTrace) -> str:
        """Who is where, or somebody's data, as they are; only the first line of each is put into the person's language."""
        blocks = [block for tc in trace.tool_calls if tc["tool"] in ("where", "profile") for block in tc["result"].get("card") or []]
        lines = [line for say, *details in blocks for line in (self._in_their_language(trace.goal, say), *details)]
        return "\n".join([f"{self._model.address}，" if self._model.address else "", *lines]).strip() if lines else ""

    @staticmethod
    def _replace_last_assistant_text(state: AgentState, text: str) -> None:
        for msg in reversed(state.context):
            if msg.role == "assistant":
                msg.content = [TextBlock(text=text)]
                break

    def _agent(self, session: Session, caller: str, trace: RunTrace) -> Agent:
        held = session.entries.get(open_matters.OPEN, [])
        matters = open_matters.alive(held, self._now_fn())
        self._forget(session, [m for m in held if m not in matters])
        session.entries[open_matters.OPEN] = matters
        last_said = next((m.get_text_content() for m in reversed(session.state.context) if m.role == "assistant"), "") or ""
        session.entries.pop(_DRAFTS, None)
        session.entries.pop(_PENDING_SCHEDULE, None)
        for matter in matters:
            for key, saved in ((_DRAFTS, "drafts"), (_PENDING_SCHEDULE, "pending")):
                if matter.get(saved):
                    session.entries[key] = matter[saved]
        tools = self.tools.available(session.entries, last_said)
        self.tools.drafts, self.tools.shown, self.tools.say_here = [], set(), ""
        self._model.about = {tool["name"]: tool["intent"] for tool in tools if tool.get("intent")}
        self._model.answering = next((tool for tool in tools if tool.get("question")), {})
        self._model.question = self._model.answering.get("question", "")
        if self._model.answering.get("name") == "asked":  # switching what was asked about is answering, not a new order
            self._model.about["home"] = "另外操作管家刚问的那几样以外的设备"
        self._middleware = IntentMiddleware(
            caller, _abilities(tools), [m for m in matters if m["tool"] in ("schedule", *(t["name"] for t in tools))],
            session.entries, trace, [t["name"] for t in tools],
        )
        self._middleware.tools = self.tools
        self._middleware.in_the_group = self.sandbox.chat_type == "group"
        return ButlerAgent(
            name="Butler",
            system_prompt=self._instructions(caller, tools),
            model=self._model,
            toolkit=Toolkit(tools=[self._function(d, session, trace) for d in tools]),
            middlewares=[self._middleware],
            state=session.state,
            context_config=ContextConfig(context_buffer_ratio=0.0),
            react_config=ReActConfig(max_iters=self.config.max_steps),
            injection_config=InjectionConfig(inject_runtime_state=False),  # the date is in the instructions
        )

    def _instructions(self, caller: str, tools: list[dict[str, Any]]) -> str:
        place = "家庭群里" if self.sandbox.chat_type == "group" else "私聊里"
        today = self._now_fn()
        person = self.sandbox.person_registry.find_person(caller) if self.sandbox.person_registry else None
        self._model.address = person.address if person is not None else ""
        registry = self.sandbox.person_registry
        self._model.labels, self._model.family = registry.titles_for(caller) if person is not None else ({}, "")
        self._model.by_person = (lambda text: registry.real_names(caller, text)[0]) if person is not None else (lambda text: text)
        self._model.veil = Veil(registry.names_with_title() if person is not None else {}, str(getattr(self.sandbox, "current_goal", "") or ""))
        lines = [
            f"当前日期：{today.year}年{today.month}月{today.day}日，星期{'一二三四五六日'[today.weekday()]}。",  # as in Qwen-Agent
            f"你是 Butler，这个家的 AI 管家，是 WhatsApp 里的一个程序，没有身体，不能出门。正在{place}跟你说话的是{caller}。",
            "要查、存、改、取消什么，就先调用工具，缺什么工具会告诉你，那时再问对方；做完用一两句自然的中文告诉对方结果。",
        ]
        people = self.sandbox.caller_people_view()
        if people:
            lines.append(f"家里其他人，照{caller}的叫法：{people}。")
        lines += [tool["context"] for tool in tools if tool.get("context")]
        return "\n".join(lines)

    def _function(self, definition: dict[str, Any], session: Session, trace: RunTrace) -> FunctionTool:
        name = definition["name"]

        async def call(**args: Any) -> str:
            self.tools.several_orders = self._model.orders > 1
            resumed = self._middleware.answered
            used = [c["args"] for c in trace.tool_calls if c["tool"] == name]
            if matter := open_matters.take([m for m in resumed if open_matters.subject(m) not in map(lambda a: open_matters.subject({"args": a}), used)], name, args):
                if not matter.get("read_back"):
                    args = open_matters.merge(matter, args)
            message, order = self.sandbox.current_goal, self._middleware.order
            if order:
                self.sandbox.current_goal, self.tools.whole = order, message
                self.tools.earlier = "\n".join(m.get_text_content() or "" for m in session.state.context)
            try:
                result = self.tools.run(name, args, session.entries)
            except Exception:  # AgentScope hands the model the bare Python error, and it answered 已为您设置好提醒
                logger.exception("The tool %s broke", name)
                result = {"ok": False, "error": "管家自己出了故障，这件没有办成。"}
            finally:
                self.sandbox.current_goal, self.tools.whole = message, ""
            args = result.pop("carried_out", args)  # with the order as the model wrote it, a look was told as 已调至
            trace.tool_calls.append({"tool": name, "args": args, "result": result})
            if result.get("read_back"):
                if name == "allow":
                    return f"还没有改。把这个照念给对方听，问对不对：{result['read_back']}"
                return f"还没有存。把这个照念给对方听，问对不对：{result['read_back']}"
            if result.get("missing"):
                # as a sentence the model asked 11 of 12 times, as JSON 10
                return result.get("ask") or f"没有存。缺：{result['missing']}。请问对方。"
            return json.dumps(result, ensure_ascii=False)

        return FunctionTool(
            call,
            name=name,
            description=definition["description"],
            input_schema=definition["input_schema"],
            permission=_ALLOWED,
            is_concurrency_safe=False,
        )
