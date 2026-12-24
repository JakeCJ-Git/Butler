"""The AgentScope core with a scripted model: tools, saved conversation, shortening."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatResponse, ChatUsage

from butler.agent_core import AgentScopeController, LocalModel, SessionStore, _answers_as_calls, _calls_as_answers, _may_go_on
from butler.agent_tools import DROPPED, ButlerTools
from butler.backend import LiveBackend
from butler.calendars import CalendarService, register_calendar_tools
from butler.controller import ButlerConfig
from butler.ha_client import HAClient
from butler.identity import PeopleStore, PersonRegistry
from butler.lists import ListStore, register_list_tool
from butler.memories import MemoryStore, register_memory_tool
from butler.permissions import PermissionStore
from butler.reminders import TZ_PLUS8, ReminderStore, register_reminder_tool
from butler.time_reader import TimeReader

from .test_feature4_calendar import _TEST_TOKEN, _FakeHACalendarServer, _seed_household

NOW = datetime(2026, 12, 22, 13, 0, 20, 345678, tzinfo=TZ_PLUS8)  # a real clock never stands on a whole second

# What the model fills in for these words; whether it does is measured with the real model, in exams/time_reader.py.
FORMS = {
    "晚上八点提醒我吃药": {"几点": "晚上8:00"},
    "后天": {"哪天": "后天"},
    "后天早上九点": {"哪天": "后天", "几点": "早上9:00"},
    "推迟半小时": {"推迟": {"小时": 0.5}},
    "每天早上八点": {"几点": "早上8:00", "重复": "每天"},
    "每个星期天的傍晚六点": {"哪天": "星期日", "几点": "下午6:00", "重复": "每星期"},
    "推迟半个小时": {"推迟": {"分钟": 30}},
    "提前十五分钟": {"提前": {"分钟": 15}},
    "提前15分钟": {"提前": {"分钟": 15}},
    "推迟一天": {"推迟": {"天": 1}},
    "晚上9点，提前十分钟": {"几点": "晚上9:00", "提早多久提醒": {"分钟": 10}},
    "明天早上九点": {"哪天": "明天", "几点": "早上9:00"},
    "半个钟后": {"过多久以后": {"小时": 0.5}},
    "明天下午3点到4点": {"哪天": "明天", "几点": "下午3:00", "到几点": "下午4:00"},
    "推迟二十分钟": {"推迟": {"分钟": 20}},
    "提前半个小时": {"提前": {"分钟": 30}},
    "26号到28号": {"哪天": "26号", "到哪天": "28号"},
    "推迟两天": {"推迟": {"天": 2}},
    "推迟两个小时": {"推迟": {"小时": 2}},
    "明天三点": {"哪天": "明天", "几点": "3:00"},
    "九点": {"几点": "9:00"},
}


def reader() -> TimeReader:
    return TimeReader(lambda messages, form: FORMS.get(messages[-1]["content"], {}))


class _Home:
    def __init__(self, folder: str) -> None:
        self.db = Path(folder) / "butler.db"
        self.people = PeopleStore(self.db)
        self.people.add_person("p_ming", "阿明", "family")
        self.people.add_person("p_mei", "阿美", "family")
        self.registry = PersonRegistry(people_store=self.people, sqlite_path=self.db)
        self.permissions = PermissionStore(self.db)
        self.stores = [ReminderStore(self.db, now_fn=lambda: NOW), ListStore(self.db), MemoryStore(self.db)]
        self.backend = LiveBackend(
            caller="阿明", chat_id="1@c.us", person_registry=self.registry, permission_store=self.permissions
        )
        for register, store in zip((register_reminder_tool, register_list_tool, register_memory_tool), self.stores):
            register(self.backend, store)

    def core(self) -> AgentScopeController:
        return AgentScopeController(
            ButlerConfig(model="scripted"), self.backend, SessionStore(str(self.db)), now_fn=lambda: NOW
        )

    def close(self) -> None:
        for store in (*self.stores, self.permissions, self.registry, self.people):
            store.close()


class _Script:
    """Plays back model answers and keeps what the model was shown."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.seen: list[str] = []

    async def __call__(self, model: Any, name: str, messages: list, tools: Any = None, tool_choice: Any = None, **kw: Any) -> ChatResponse:
        self.seen.append("\n".join(message.model_dump_json() for message in messages))
        answer = self.answers.pop(0)
        if isinstance(answer, str):
            content = [TextBlock(text=answer)]
        else:
            content = [ToolCallBlock(id=f"c{len(self.seen)}", name=answer[0], input=answer[1])]
        return ChatResponse(content=content, is_last=True, usage=ChatUsage(input_tokens=100, output_tokens=5, time=0.1))


class TestCore(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = _Home(self._folder.name)

    def tearDown(self) -> None:
        self.home.close()
        self._folder.cleanup()

    def _script(self, *answers: Any) -> _Script:
        script = _Script(*answers)

        async def call(model: Any, *args: Any, **kwargs: Any) -> ChatResponse:
            return await script(model, *args, **kwargs)

        def fill(model: Any, messages: list[dict[str, str]], form: dict[str, Any]) -> dict[str, Any]:
            return FORMS.get(messages[-1]["content"], {})

        for name, fake in (("_call_api", call), ("intents", AsyncMock(return_value=[])), ("only_heard", AsyncMock(return_value=False)), ("fill", fill)):
            patcher = patch.object(LocalModel, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        return script

    def test_an_order_answered_with_talk_is_asked_again_as_calls(self) -> None:
        from ollama import ChatResponse as OllamaAnswer

        asked: list[dict[str, Any]] = []
        answers = [
            "B",  # the intent step
            "好的，已经提醒您了。",
            '[{"name": "reminder", "arguments": {"action": "add", "text": "吃药", "when": "晚上八点"}}]',
            "今晚八点提醒您吃药。",
        ]

        async def chat(**request: Any) -> OllamaAnswer:
            asked.append(request)
            return OllamaAnswer(message={"role": "assistant", "content": answers.pop(0)}, prompt_eval_count=10, eval_count=5, done=True)

        core = self.home.core()
        self.addCleanup(core.close)
        core._model.client = SimpleNamespace(chat=chat)
        core._model._form_client = SimpleNamespace(
            chat=lambda **request: OllamaAnswer(message={"role": "assistant", "content": '{"几点": "晚上8:00"}'}, done=True)
        )
        with patch("butler.agent_core.INTENTS", {"list": "清单", "reminder": "提醒"}):
            trace = core.run("晚上八点提醒我吃药", caller="阿明", chat_type="dm")
        self.assertEqual([c["args"]["text"] for c in trace.tool_calls], ["吃药"])
        self.assertEqual(trace.final_output, "今晚八点提醒您吃药。")
        self.assertIsNone(asked[1]["format"])
        self.assertEqual(asked[2]["format"]["type"], "array")
        self.assertNotIn("reply", [t["function"]["name"] for t in asked[1]["tools"]])
        self.assertFalse(asked[3]["tools"])  # the answer is written from a clean page
        self.assertIn("【办好了】提醒·新增", asked[3]["messages"][-1]["content"])
        self.assertNotIn("晚上八点提醒我吃药", asked[3]["messages"][-1]["content"])  # beside it the wish was told as done

        kept = trace.sample  # the whole turn, in the format Alibaba's ms-swift trains on
        self.assertEqual(kept["intent"], "reminder")
        self.assertEqual([m["role"] for m in kept["messages"]], ["system", "user", "tool_call", "tool_response", "assistant"])
        self.assertEqual(kept["messages"][1]["content"], "晚上八点提醒我吃药")
        call = json.loads(kept["messages"][2]["content"])
        self.assertEqual((call["name"], call["arguments"]["when"]), ("reminder", "晚上八点"))
        self.assertIn("reply", [t["function"]["name"] for t in kept["tools"]])

    def _talk(self, said: str, *answers: Any) -> tuple[Any, list[dict[str, Any]]]:
        """One message, with the model's raw answers played back and what it was sent."""
        from ollama import ChatResponse as OllamaAnswer

        asked: list[dict[str, Any]] = []
        left = list(answers)

        async def chat(**request: Any) -> OllamaAnswer:
            asked.append(request)
            answer = left.pop(0)
            message = {"content": answer} if isinstance(answer, str) else {"content": "", "tool_calls": [{"function": answer}]}
            return OllamaAnswer(message={"role": "assistant", **message}, prompt_eval_count=10, eval_count=5, done=True)

        core = self.home.core()
        self.addCleanup(core.close)
        core._model.client = SimpleNamespace(chat=chat)
        with patch("butler.agent_core.INTENTS", {"list": "清单", "cannot": "办不到"}):
            return core.run(said, caller="阿明", chat_type="dm"), asked

    def test_what_no_tool_can_do_is_answered_as_not_done(self) -> None:
        trace, asked = self._talk(
            "跟阿姨说我晚点到",
            "B",
            {"name": "cannot", "arguments": {"what": "转告阿姨"}},
            {"name": "reply", "arguments": {"text": "这个我还不会，没有转告。"}},
        )
        self.assertEqual([t["function"]["name"] for t in asked[1]["tools"]], ["cannot"])
        self.assertNotIn("你会做的事", asked[1]["messages"][0]["content"])
        self.assertFalse(trace.tool_calls[0]["result"]["ok"])
        self.assertEqual(trace.final_output, "这个我还不会，没有转告。")

    def test_two_orders_that_stay_in_one_piece_put_both_forms_in_front_of_the_model(self) -> None:
        look = {"name": "list", "arguments": {"action": "look", "board": "shopping"}}
        cab = json.dumps([{"name": "cannot", "arguments": {"what": "叫车"}}], ensure_ascii=False)
        said = "看看清单，再帮我叫车"
        with patch.object(LocalModel, "fill", return_value={"件": [said]}):
            trace, asked = self._talk(said, "AB", look, "好的。", cab, {"name": "reply", "arguments": {"text": "清单是空的，叫车我不会。"}})
        self.assertEqual([t["function"]["name"] for t in asked[1]["tools"]], ["list", "cannot"])
        # Only the first was called for: the other form comes next, alone, and once.
        self.assertEqual([t["function"]["name"] for t in asked[2]["tools"]], ["cannot"])
        self.assertEqual(asked[3]["format"]["maxItems"], 1)
        self.assertEqual([c["tool"] for c in trace.tool_calls], ["list", "cannot"])
        self.assertEqual(trace.sample["intent"], "list cannot")

    def test_a_tool_that_breaks_is_told_as_not_done(self) -> None:
        look = {"name": "list", "arguments": {"action": "look", "board": "shopping"}}
        with patch("butler.agent_tools.ButlerTools._list", side_effect=NameError("json")), self.assertLogs("butler.agent_core", "ERROR"):
            answer = {"name": "reply", "arguments": {"text": "出了故障，没有看到。"}}
            trace, asked = self._talk("看看清单", "A", look, answer, answer)  # it may try again, then the answer is written
        self.assertFalse(trace.tool_calls[0]["result"]["ok"])
        told = asked[-1]["messages"][0]  # the page the answer is written from
        self.assertIn("【没办成】清单·查看", told["content"])
        self.assertIn("没有办成", told["content"])
        self.assertNotIn("NameError", told["content"])

    def test_talk_is_not_kept_and_not_asked_for_a_result(self) -> None:
        trace, asked = self._talk("昨天塞车塞了两个小时", "D", {"name": "reply", "arguments": {"text": "辛苦了。"}})
        self.assertEqual([t["function"]["name"] for t in asked[1]["tools"]], ["cannot", "reply"])
        self.assertNotIn("结果", asked[1]["tools"][-1]["function"]["description"])
        self.assertIn("在聊天", asked[1]["messages"][0]["content"])
        self.assertNotIn("你会做的事", asked[1]["messages"][0]["content"])
        self.assertEqual((trace.tool_calls, trace.final_output), ([], "辛苦了。"))

        abilities, asked_ab = self._talk("你会做什么", "C", {"name": "reply", "arguments": {"text": "我会管清单。"}})
        self.assertIn("你会做的事", asked_ab[1]["messages"][0]["content"])
        self.assertEqual((abilities.tool_calls, abilities.final_output), ([], "我会管清单。"))

    def test_the_intent_step_sees_what_the_butler_said_last(self) -> None:
        core = self.home.core()
        self.addCleanup(core.close)
        self._script("几点提醒您？", "好的。")
        core.run("提醒我吃药", caller="阿明", chat_type="dm")
        core.run("三点", caller="阿明", chat_type="dm")
        self.assertEqual(LocalModel.intents.await_args.args[2], "几点提醒您？")

    def test_a_job_that_lacks_something_is_remembered_until_it_is_dropped(self) -> None:
        self._script(("reminder", json.dumps({"action": "add", "text": "交电费"}, ensure_ascii=False)), "几点提醒您？", "好的，不提醒了。", "不客气。")
        core = self.home.core()
        self.addCleanup(core.close)
        core.run("提醒我交电费", caller="阿明", chat_type="dm")
        core._model.dropping = True  # what the first question says to 算了
        self.assertIn("交电费", core.run("算了", caller="阿明", chat_type="dm").final_output)
        core.run("谢谢", caller="阿明", chat_type="dm")
        waiting = [call.args[3] for call in LocalModel.intents.await_args_list]
        self.assertEqual(waiting, [None, {"tool": "reminder", "missing": "时间"}, None])

    def test_dropping_it_is_a_choice_only_while_something_is_unfinished(self) -> None:
        asked: list[str] = []

        async def chat(**request: Any) -> Any:
            asked.append("\n".join(m["content"] for m in request["messages"]))
            return SimpleNamespace(message=SimpleNamespace(content="B"))

        model = LocalModel(model="m", base_url="http://127.0.0.1:1", num_ctx=8192, keep_alive="1m")
        model.client = SimpleNamespace(chat=chat)
        waiting = {"tool": "tell", "missing": "要说什么"}
        self.assertEqual(asyncio.run(model.intents("算了", ["tell"], "要说什么？", waiting)), [])
        self.assertEqual(asyncio.run(model.intents("你好", ["tell"])), [])
        self.assertIn(DROPPED, asked[0])
        self.assertIn("管家正在办：带话给家里人，还缺：要说什么\n管家上一句：要说什么？\n对方现在说：算了", asked[0])
        self.assertNotIn(DROPPED, asked[1])

    def test_a_reply_does_not_count_as_the_required_call(self) -> None:
        from ollama import ChatResponse as OllamaAnswer

        answers: list[dict[str, Any]] = [
            {"content": "B"},  # the first message is only a greeting
            {"content": "您好。"},
            {"content": "A"},
            {"content": "A"},  # and by itself too, so it is no thank-you
            {"tool_calls": [{"function": {"name": "reply", "arguments": {"text": "冷气已调好。"}}}]},
            {"content": '[{"name": "reminder", "arguments": {"action": "look"}}]'},
            {"content": "没有提醒。"},  # it may still change one after looking
            {"content": "没有提醒。"},
        ]
        asked: list[dict[str, Any]] = []

        async def chat(**request: Any) -> OllamaAnswer:
            asked.append(request)
            return OllamaAnswer(message={"role": "assistant", "content": "", **answers.pop(0)}, prompt_eval_count=10, eval_count=5, done=True)

        core = self.home.core()
        self.addCleanup(core.close)
        core._model.client = SimpleNamespace(chat=chat)
        with patch("butler.agent_core.INTENTS", {"reminder": "提醒"}):
            core.run("你好", caller="阿明", chat_type="dm")
            trace = core.run("我有哪些提醒", caller="阿明", chat_type="dm")
        self.assertNotIn("reply", [t["function"]["name"] for t in asked[4]["tools"]])
        self.assertEqual([c["tool"] for c in trace.tool_calls], ["reminder"])
        self.assertIn("reply", str(asked[4]["messages"]))
        self.assertNotIn("reply", str(asked[5]["messages"]))

    def test_what_was_talked_about_outlasts_a_thank_you(self) -> None:
        from agentscope.message import AssistantMsg, UserMsg

        from butler.agent_core import _HEARD, _said_last

        thanks = UserMsg("阿明", "谢谢")
        thanks.metadata[_HEARD] = True
        talk = [UserMsg("阿明", "谁能开我房间"), AssistantMsg("butler", "现在有小芳。"), thanks, AssistantMsg("butler", "不客气。")]
        self.assertEqual(_said_last(talk), "现在有小芳。")
        kept = [type(m).model_validate_json(m.model_dump_json()) for m in talk]  # as after a restart
        self.assertEqual(_said_last([*kept, UserMsg("阿明", "不给她用了")]), "现在有小芳。")
        told = [*talk, AssistantMsg("butler", "洗衣机好了，拿了吗？")]  # told by itself afterwards
        self.assertEqual(_said_last(told), "洗衣机好了，拿了吗？")
        self.assertEqual(_said_last([*talk, UserMsg("阿明", "今天好累"), AssistantMsg("butler", "早点休息。")]), "早点休息。")
        self.assertEqual(_said_last([]), "")

    def test_an_unreadable_call_is_asked_for_in_the_fixed_format(self) -> None:
        from ollama import ChatResponse as OllamaAnswer
        from ollama import ResponseError

        broken = ResponseError("XML syntax error on line 12: unexpected EOF", 500)
        answers: list[Any] = [
            {"content": "A"}, broken, {"content": '[{"name": "reminder", "arguments": {"action": "look"}}]'},
            {"content": "没有提醒。"}, {"content": "没有提醒。"},
        ]
        asked: list[dict[str, Any]] = []

        async def chat(**request: Any) -> OllamaAnswer:
            asked.append(request)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return OllamaAnswer(message={"role": "assistant", "content": "", **answer}, prompt_eval_count=10, eval_count=5, done=True)

        core = self.home.core()
        self.addCleanup(core.close)
        core._model.client = SimpleNamespace(chat=chat)
        with patch("butler.agent_core.INTENTS", {"reminder": "提醒"}):
            trace = core.run("我有哪些提醒", caller="阿明", chat_type="dm")
        self.assertEqual(([c["tool"] for c in trace.tool_calls], trace.final_output), (["reminder"], "没有提醒。"))
        self.assertIsNotNone(asked[2]["format"])

    def test_a_wrongly_filled_form_is_asked_for_in_the_fixed_format(self) -> None:
        from ollama import ChatResponse as OllamaAnswer

        wrong = {"function": {"name": "reminder", "arguments": {"action": '["look"]'}}}
        answers: list[dict[str, Any]] = [
            {"content": "A"}, {"tool_calls": [wrong]}, {"content": '[{"name": "reminder", "arguments": {"action": "look"}}]'},
            {"content": "没有提醒。"}, {"content": "没有提醒。"},
        ]
        asked: list[dict[str, Any]] = []

        async def chat(**request: Any) -> OllamaAnswer:
            asked.append(request)
            return OllamaAnswer(message={"role": "assistant", "content": "", **answers.pop(0)}, prompt_eval_count=10, eval_count=5, done=True)

        core = self.home.core()
        self.addCleanup(core.close)
        core._model.client = SimpleNamespace(chat=chat)
        with patch("butler.agent_core.INTENTS", {"reminder": "提醒"}):
            trace = core.run("我有哪些提醒", caller="阿明", chat_type="dm")
        self.assertEqual([(c["tool"], c["args"]["action"]) for c in trace.tool_calls], [("reminder", "look")])
        self.assertIsNotNone(asked[2]["format"])
        self.assertNotIn("Input validation failed", str(asked))

    def test_tool_call_then_answer(self) -> None:
        self._script(("reminder", '{"action": "add", "text": "吃药", "when": "晚上八点"}'), "今晚八点提醒您吃药。")
        core = self.home.core()
        trace = core.run("晚上八点提醒我吃药", caller="阿明", chat_type="dm")
        core.close()
        self.assertEqual(trace.final_output, "今晚八点提醒您吃药。")
        self.assertEqual(trace.tool_calls[0]["result"]["reminder"]["when"], "12月22日（周二，今天）20:00")

    def test_conversation_survives_a_restart_and_stays_with_the_person(self) -> None:
        script = self._script("好的，几点？", "记得。", "您好。")
        core = self.home.core()
        core.run("提醒我吃药", caller="阿明", chat_type="dm")
        core.close()
        core = self.home.core()
        core.run("晚上八点", caller="阿明", chat_type="dm")
        core.run("你好", caller="阿美", chat_type="dm")
        core.close()
        self.assertIn("提醒我吃药", script.seen[1])
        self.assertIn("好的，几点？", script.seen[1])
        self.assertNotIn("吃药", script.seen[2])

    def test_oldest_turns_are_dropped_when_it_gets_long(self) -> None:
        script = self._script(*(f"回答{i}" for i in range(12)))
        core = self.home.core()
        for i in range(12):
            core.run(f"第{i}句" + "长" * 400, caller="阿明", chat_type="dm")
        core.close()
        self.assertIn("第0句", script.seen[3])
        self.assertNotIn("第0句", script.seen[-1])
        self.assertIn("第10句", script.seen[-1])
        self.assertIn("第11句", script.seen[-1])

    def test_after_a_look_at_messages_or_timers_nothing_else_is_done(self) -> None:
        look = lambda tool: _may_go_on({"tool": tool, "args": {"action": "look"}, "result": {"ok": True}})
        self.assertEqual([t for t in ("tell", "schedule_manage", "list", "home_look", "calendar", "reminder", "file") if look(t)], ["home_look", "calendar", "reminder", "file"])

    def test_long_forms_of_tools_do_not_push_the_conversation_out(self) -> None:
        """最后一个不要了 came without the list shown just before, and all four things on it were removed."""
        script = self._script("回答0", "回答1")
        core = self.home.core()
        real = core.tools.available

        def available(entries: dict[str, Any], last_said: str = "") -> list[dict[str, Any]]:
            return [{**tool, "description": tool["description"] + "长" * 4000} for tool in real(entries)]

        with patch.object(core.tools, "available", available):
            for i in range(2):
                core.run(f"第{i}句", caller="阿明", chat_type="dm")
        core.close()
        self.assertIn("第0句", script.seen[-1])

    def test_the_question_survives_when_it_gets_long_while_answering(self) -> None:
        look = ("reminder", '{"action": "look"}')
        script = self._script(*(f"回答{i}" for i in range(9)), look, "没有提醒。", "没有提醒。")
        core = self.home.core()
        for i in range(9):
            core.run(f"第{i}句" + "长" * 400, caller="阿明", chat_type="dm")
        with patch.object(ButlerTools, "run", return_value={"ok": True, "reminders": "没有提醒" + "长" * 3000}):
            trace = core.run("我有哪些提醒" + "长" * 200, caller="阿明", chat_type="dm")
        core.close()
        self.assertEqual(trace.final_output, "没有提醒。")
        # after looking it may still change one, so the model is asked with everything once, then the page is written
        self.assertIn("第6句", script.seen[-3])
        self.assertNotIn("第6句", script.seen[-2])
        self.assertIn("我有哪些提醒", script.seen[-2])
        self.assertIn("我有哪些提醒", script.seen[-1])

    def test_an_answer_is_a_tool_call_for_the_model(self) -> None:
        shown = _answers_as_calls([{"role": "user", "content": "谢谢"}, {"role": "assistant", "content": "不客气"}])
        self.assertEqual([m["role"] for m in shown], ["user", "assistant", "tool"])
        self.assertEqual(shown[1]["tool_calls"][0]["function"], {"name": "reply", "arguments": {"text": "不客气"}})

        answer = ToolCallBlock(id="1", name="reply", input='{"text": "不客气"}')
        action = ToolCallBlock(id="2", name="clock", input="{}")
        self.assertEqual([b.text for b in _calls_as_answers([answer])], ["不客气"])
        self.assertEqual(_calls_as_answers([answer, action]), [action])


class TestTools(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.home = _Home(self._folder.name)
        self.tools = ButlerTools(self.home.backend, lambda: NOW, reader())
        self.entries: dict[str, dict[str, Any]] = {}

    def tearDown(self) -> None:
        self.home.close()
        self._folder.cleanup()

    def _run(self, tool: str, **args: Any) -> dict[str, Any]:
        return self.tools.run(tool, args, self.entries)

    def test_only_connected_tools_are_shown(self) -> None:
        self.assertEqual([t["name"] for t in self.tools.available()], ["reminder", "list", "memory", "clock", "cannot"])

    def test_reminder_add_move_and_repeat(self) -> None:
        self.assertIn("几点提醒", self._run("reminder", action="add", text="交电费", when="后天")["missing"])
        with patch.dict(FORMS, {"6月18号，提前两个月": {"哪天": "6月18号", "提早多久提醒": {"月": 2}}}):
            asked = self._run("reminder", action="add", text="准备三十周年", when="6月18号，提前两个月")
        self.assertIn("2027年4月18日几点", asked["ask"])
        self.assertIn("时间", self._run("reminder", action="add", text="交电费")["missing"])
        made = self._run("reminder", action="add", text="交电费", when="后天早上九点")["reminder"]
        moved = self._run("reminder", action="change", reminder_id=made["reminder_id"], when="推迟半小时")["reminder"]
        self.assertEqual(moved["when"], "12月24日（周四，后天）09:30")
        daily = self._run("reminder", action="add", text="量血压", when="每天早上八点")["reminder"]
        self.assertEqual((daily["when"], daily["repeat"]), ("12月23日（周三，明天）08:00", "每天"))

    def test_a_change_that_changes_nothing_is_not_called_done(self) -> None:
        made = self._run("reminder", action="add", text="浇花", when="每个星期天的傍晚六点")["reminder"]
        rid = made["reminder_id"]
        self.assertIs(False, self._run("reminder", action="change", reminder_id=rid, when="每个星期天的傍晚六点")["changed"])
        moved = self._run("reminder", action="later", reminder_id=rid, how_long="半个小时")["reminder"]
        self.assertEqual((moved["when"], moved["repeat"]), ("12月27日（周日）18:30", "每周日"))
        moved = self._run("reminder", action="earlier", reminder_id=rid, how_long="十五分钟")["reminder"]
        self.assertEqual(moved["when"], "12月27日（周日）18:15")
        moved = self._run("reminder", action="later", reminder_id=rid, how_long="一天")["reminder"]
        self.assertEqual((moved["when"], moved["repeat"]), ("12月28日（周一）18:15", "每周一"))
        self.assertIn("missing", self._run("reminder", action="later", reminder_id=rid))

    def test_added_with_a_head_start(self) -> None:
        early = self._run("reminder", action="add", text="关门", when="晚上9点", how_long="提前十分钟")["reminder"]
        self.assertEqual(early["when"], "12月22日（周二，今天）20:50")

    def test_in_half_an_hour_by_a_clock_with_seconds(self) -> None:
        soon = self._run("reminder", action="add", text="收衣服", when="半个钟后")["reminder"]
        self.assertEqual(soon["when"], "12月22日（周二，今天）13:31")

    def test_which_words_the_time_is_read_from(self) -> None:
        def at(message: str, several: bool = False, **args: Any) -> str:
            self.home.backend.current_goal, self.tools.several_orders = message, several
            return self._run("reminder", action="add", text="出门", **args)["reminder"]["when"]

        # left out of the copy: the message has it
        self.assertEqual(at("明天三点", when="三点"), "12月23日（周三，明天）15:00")
        # said before the last message, or one order of several: the copy has it
        self.assertEqual(at("九点", when="明天早上九点"), "12月23日（周三，明天）09:00")
        self.assertEqual(at("晚上八点提醒我吃药", several=True, when="明天三点"), "12月23日（周三，明天）15:00")

    def test_a_cancelled_reminder_points_to_the_current_ones(self) -> None:
        old = self._run("reminder", action="add", text="浇花", when="明天早上九点")["reminder"]["reminder_id"]
        self._run("reminder", action="cancel", reminder_id=old)
        new = self._run("reminder", action="add", text="浇花", when="明天早上九点")["reminder"]["reminder_id"]
        failed = self._run("reminder", action="earlier", reminder_id=old, how_long="15分钟")
        self.assertFalse(failed["ok"])
        self.assertEqual([r["reminder_id"] for r in failed["current_reminders"]], [new])

    def test_each_thing_on_a_list_is_answered_for(self) -> None:
        self._run("list", action="add", board="shopping", things=["牛奶", "鸡蛋", "面包"])
        result = self._run("list", action="done", board="shopping", things=["鸡蛋", "面包", "菜"])
        self.assertEqual((result["ok"], result["things"]), (False, ["鸡蛋", "面包"]))
        self.assertIn("菜", result["not_done"][0])
        self.assertEqual(self._run("list", action="look", board="shopping")["things"], ["牛奶"])

    def test_memory_is_private_until_shared(self) -> None:
        self.assertEqual(self._run("memory", action="save", text="我不吃香菜")["ok"], True)
        self.home.backend.caller = "阿美"
        self.assertEqual(self._run("memory", action="search", text="香菜")["found"], "没有找到")
        self.home.backend.caller = "阿明"
        self.assertEqual(self._run("memory", action="share", which=["我不吃香菜"])["ok"], True)
        self.home.backend.caller = "阿美"
        self.assertEqual(self._run("memory", action="search", text="香菜")["found"], ["我不吃香菜"])

    def test_calendar_moves_by_an_amount(self) -> None:
        ha = _FakeHACalendarServer()
        self.addCleanup(ha.close)
        people, registry, store = _seed_household(Path(self._folder.name) / "calendar.db")
        for thing in (store, registry, people):
            self.addCleanup(thing.close)
        backend = LiveBackend(caller="阿明", chat_type="dm", person_registry=registry)
        client = HAClient(ha.base_url, _TEST_TOKEN)
        register_calendar_tools(
            backend, CalendarService(ha_client=client, calendar_store=store, backend=backend, clock=lambda: NOW)
        )
        tools, entries = ButlerTools(backend, lambda: NOW, reader()), {}

        def when(**args: Any) -> str:
            return tools.run("calendar", args, entries)["event"]["when"]

        made = tools.run("calendar", {"action": "add", "title": "看牙医", "when": "明天下午3点到4点"}, entries)["event"]
        event = made["event_id"]
        self.assertEqual(when(action="later", event_id=event, how_long="二十分钟"), "12月23日（周三，明天）15:20 到 16:20")
        self.assertEqual(when(action="earlier", event_id=event, how_long="半个小时"), "12月23日（周三，明天）14:50 到 15:50")
        self.assertEqual(when(action="later", event_id=event, how_long="一天"), "12月24日（周四，后天）14:50 到 15:50")
        trip = tools.run("calendar", {"action": "add", "title": "去槟城", "when": "26号到28号"}, entries)["event"]["event_id"]
        self.assertEqual(when(action="later", event_id=trip, how_long="两天"), "12月28日（周一） 到 12月30日（周三）全天")
        self.assertEqual(when(action="change", event_id=trip, when="后天"), "12月24日（周四，后天） 到 12月26日（周六）全天")
        moved = tools.run("calendar", {"action": "later", "event_id": trip, "how_long": "两个小时"}, entries)
        self.assertIn("missing", moved)  # whole days have no hour to move

        # Cancelled ones are no plans, and cancelling them again is no failure: on 2026-12-24 both were told as if they were.
        self.assertTrue(tools.run("calendar", {"action": "cancel", "event_id": event}, entries)["ok"])
        seen = tools.run("calendar", {"action": "look", "when": "后天"}, entries)
        self.assertNotIn("看牙医", str(seen))
        again = tools.run("calendar", {"action": "cancel", "event_id": event}, entries)
        self.assertEqual((again["ok"], again["changed"]), (True, False))
        self.assertIn("看牙医", again["event"])
        # An invented number gets the real entries to choose from.
        offered = tools.run("calendar", {"action": "cancel", "event_id": "20261224", "when": "后天"}, entries)
        self.assertEqual((offered["ok"], [e["event_id"] for e in offered["events"]]), (False, [trip]))
        # One known entry of a day that has more: the whole day is shown first, then the choice counts.
        extra = tools.run("calendar", {"action": "add", "title": "买菜", "when": "后天"}, entries)["event"]["event_id"]
        tools.shown, backend.current_goal = set(), "后天"
        first = tools.run("calendar", {"action": "cancel", "event_id": extra}, entries)
        self.assertEqual((first["ok"], {e["event_id"] for e in first["events"]}), (False, {trip, extra}))
        self.assertTrue(tools.run("calendar", {"action": "cancel", "event_id": extra}, entries)["ok"])
        backend.current_goal = ""
        back = tools.run("calendar", {"action": "restore", "event_id": extra}, entries)
        self.assertTrue(back["ok"])
        back = tools.run("calendar", {"action": "restore"}, entries)
        self.assertEqual([e["title"] for e in back["events"]], ["看牙医"])
        self.assertTrue(tools.run("calendar", {"action": "restore", "event_id": event}, entries)["ok"])
        self.assertIn("看牙医", str(tools.run("calendar", {"action": "look", "when": "后天"}, entries)["events"]))


if __name__ == "__main__":
    unittest.main()
