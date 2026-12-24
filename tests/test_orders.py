"""Several orders in one message: each is done on its own, and only what the tools did is told."""

from __future__ import annotations

import json
import tempfile
import unittest
import uuid
from typing import Any
from unittest.mock import AsyncMock, patch

from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatResponse, ChatUsage

from butler.agent_core import IntentMiddleware, LocalModel
from butler.agent_tools import ButlerTools

from .test_agent_core import FORMS, _Home, _Script

SAID = "加牛奶，晚上八点提醒我吃药"
PARTS = {"加牛奶": ["list"], "晚上八点提醒我吃药": ["reminder"]}
MILK = ("list", '{"action": "add", "board": "shopping", "things": ["牛奶"]}')
PILLS = ("reminder", '{"action": "add", "text": "吃药", "when": "晚上八点"}')


class TestOrders(unittest.TestCase):
    def setUp(self) -> None:
        self._folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._folder.cleanup)
        self.home = _Home(self._folder.name)
        self.addCleanup(self.home.close)
        self.goals: list[str] = []
        self.real_model = False

    def _run(self, *answers: Any, said: str = SAID, parts: dict[str, list[str]] = PARTS) -> tuple[Any, _Script]:
        script = _Script(*answers)
        everything = list(dict.fromkeys(kind for kinds in parts.values() for kind in kinds))

        async def call(model: Any, *args: Any, **kwargs: Any) -> Any:
            self.goals.append(self.home.backend.current_goal)
            return await script(model, *args, **kwargs)

        async def intents(model: Any, text: str, *_: Any) -> list[str]:
            return parts.get(text, everything)

        def fill(model: Any, messages: list[dict[str, str]], form: dict[str, Any]) -> dict[str, Any]:
            return {"件": list(parts)} if "件" in form["properties"] else FORMS.get(messages[-1]["content"], {})

        fakes = {
            "_call_api": call, "intents": intents, "fill": fill,
            "only_heard": AsyncMock(return_value=False), "choose_one": AsyncMock(return_value="A"),
        }
        if self.real_model:
            del fakes["_call_api"]
        for name, fake in fakes.items():
            patcher = patch.object(LocalModel, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        core = self.home.core()
        self.addCleanup(core.close)
        return core.run(said, caller="阿明"), script

    def test_each_order_is_done_and_the_answer_comes_last(self) -> None:
        trace, script = self._run(MILK, PILLS, "都办好了。")
        self.assertEqual([c["tool"] for c in trace.tool_calls], ["list", "reminder"])
        self.assertTrue(all(c["result"]["ok"] for c in trace.tool_calls))
        self.assertEqual(trace.final_output, "都办好了。")
        self.assertEqual(len(script.seen), 3)

    def test_an_order_does_not_see_what_became_of_the_one_before(self) -> None:
        _, script = self._run(MILK, PILLS, "都办好了。")
        self.assertIn("晚上八点提醒我吃药", script.seen[1].splitlines()[-1])
        self.assertNotIn("加牛奶", script.seen[1].splitlines()[-1])
        self.assertNotIn("tool_call", script.seen[1])

    def test_the_answer_is_written_from_what_happened_and_not_from_the_wish(self) -> None:
        _, script = self._run(MILK, ("reminder", '{"action": "add", "text": "吃药", "when": "没说"}'), "还缺时间。",
                              said="加牛奶，提醒我吃药", parts={"加牛奶": ["list"], "提醒我吃药": ["reminder"]})
        page = script.seen[2]
        self.assertNotIn("加牛奶，提醒我吃药", page)
        self.assertIn("【没有存】", page)
        self.assertIn("以上有 1 件还没有办好", page)

    def test_an_order_the_model_talks_past_does_not_end_the_message(self) -> None:
        refused = ("list", '{"action": "done", "board": "shopping", "things": ["面包"]}')
        trace, _ = self._run(refused, "清单上没有面包。", PILLS, "提醒好了，面包不在清单上。",
                             said="面包买了，晚上八点提醒我吃药", parts={"面包买了": ["list"], "晚上八点提醒我吃药": ["reminder"]})
        self.assertEqual([(c["tool"], bool(c["result"].get("ok"))) for c in trace.tool_calls], [("list", False), ("reminder", True)])
        self.assertEqual(trace.final_output, "提醒好了，面包不在清单上。")

    def test_a_time_that_leans_on_another_order_is_worked_out(self) -> None:
        words = "明天早上九点，提前半小时提醒我"
        with patch.dict(FORMS, {words: {"哪天": "明天", "几点": "早上9:00", "提早多久提醒": {"分钟": 30}}}):
            trace, _ = self._run(
                MILK, ("reminder", '{"action": "add", "text": "开会", "when": "明天早上九点"}'), "好了。",
                said="明天早上九点开会前加牛奶，提前半小时提醒我", parts={"加牛奶": ["list"], "提前半小时提醒我": ["reminder"]},
            )
        self.assertIn("8:30", json.dumps(trace.tool_calls[1]["result"], ensure_ascii=False))

    def test_a_day_nobody_said_is_not_taken(self) -> None:
        invented = ("reminder", '{"action": "add", "text": "吃药", "when": "后天早上九点"}')
        trace, _ = self._run(MILK, invented, "几点？", said="加牛奶，提醒我吃药", parts={"加牛奶": ["list"], "提醒我吃药": ["reminder"]})
        self.assertEqual(trace.tool_calls[1]["result"]["missing"], "时间")

    def test_the_message_is_whole_again_afterwards(self) -> None:
        self._run(MILK, PILLS, "都办好了。")
        self.assertEqual(self.home.backend.current_goal, SAID)

    def test_one_order_is_not_taken_apart(self) -> None:
        with patch.object(IntentMiddleware, "_apart", AsyncMock(side_effect=AssertionError("not needed"))):
            trace, _ = self._run(MILK, "记下了。", said="加牛奶", parts={"加牛奶": ["list"]})
        self.assertEqual(len(trace.tool_calls), 1)

    def test_a_message_to_nobody_named_is_not_sent(self) -> None:
        from types import SimpleNamespace

        from butler.agent_tools import ButlerTools, tell_tool

        sent: list[Any] = []
        relay = SimpleNamespace(recipients=lambda: [("p_mei", "阿美")], sent_by_caller=lambda: [])
        backend = SimpleNamespace(relay=relay, visitor=None, execute=lambda *a: sent.append(a) or {"ok": True})
        self.assertIn("没说", tell_tool(backend)["input_schema"]["properties"]["to"]["items"]["enum"])
        result = ButlerTools._tell(SimpleNamespace(backend=backend), {"action": "send", "to": ["没说"], "words": "扫客厅"}, {})
        self.assertEqual((result["ok"], result["missing"], sent), (False, "要跟谁说", []))

    def test_an_answer_written_beside_the_form_does_not_do_it_again(self) -> None:
        asked: list[str] = []

        async def parse(model: Any, started: Any, response: Any) -> Any:
            return response

        async def ask(veil: Any, client: Any, **request: Any) -> Any:
            asked.append(request["tools"][0]["function"]["name"] if request["tools"] else "")
            made = {"list": [MILK, ("reply", '{"text": "加好了。"}')], "reminder": [PILLS]}.get(asked[-1], [])
            blocks = [ToolCallBlock(id=uuid.uuid4().hex, name=n, input=i) for n, i in made] or [TextBlock(text="都办好了。")]
            return ChatResponse(content=blocks, is_last=True, usage=ChatUsage(input_tokens=0, output_tokens=0, time=0.0))

        self.real_model = True
        with patch.object(LocalModel, "_parse_completion_response", parse), patch("butler.veil.Veil.ask", ask):
            trace, _ = self._run()
        self.assertEqual([c["tool"] for c in trace.tool_calls], ["list", "reminder"])
        self.assertEqual(asked, ["list", "reminder", ""])

    def test_looking_and_switching_stay_on_one_order(self) -> None:
        looks, switches = IntentMiddleware, []

        async def next_order(middleware: Any, *_: Any) -> Any:
            switches.append(list(middleware._orders))
            raise RuntimeError("seen")

        parts = {"大厅的灯开着吗": ["home_look"], "开着的话关掉": ["home"], "再加牛奶": ["list"]}
        with patch.object(looks, "_next_order", next_order), self.assertRaises(RuntimeError):
            self._run("", said="大厅的灯开着吗，开着的话关掉，再加牛奶", parts=parts)
        self.assertEqual(switches, [[("home_look", "大厅的灯开着吗；开着的话关掉"), ("list", "再加牛奶")]])

    def test_words_nobody_said_are_copied_once_more_from_the_order(self) -> None:
        tools = ButlerTools(self.home.backend, None, fill=lambda messages, form: {"原话": "saya dah makan"})
        self.home.backend.current_goal = "lepas tu beritahu mak saya dah makan"
        tools.whole = "ingatkan saya buang sampah, lepas tu beritahu mak saya dah makan"
        self.assertEqual(tools._their_words("我已经把垃圾扔了"), "saya dah makan")
        self.assertEqual(tools._their_words("saya sudah makan"), "saya sudah makan")
        tools.earlier = "师傅说明天来"
        self.assertEqual(tools._their_words("师傅明天来"), "师傅明天来")  # said a little earlier
        tools.whole = ""
        self.assertEqual(tools._their_words("我已经把垃圾扔了"), "我已经把垃圾扔了")  # the only order of its message



if __name__ == "__main__":
    unittest.main()
