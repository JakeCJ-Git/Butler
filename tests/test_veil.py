"""No real name on the way to the model, and the person's own words back again on the way from it."""

from __future__ import annotations

import json
import unittest
from typing import Any

from ollama import ChatResponse

from butler.veil import Veil

NAMES = {"陈小龙": "二少爷", "小龙": "二少爷", "Jan": "二少爷", "陈秀英": "夫人"}


class _Client:
    def __init__(self, **message: Any) -> None:
        self.message, self.asked = message, {}

    def chat(self, **request: Any) -> ChatResponse:
        self.asked = request
        return ChatResponse(message={"role": "assistant", "content": "", **self.message}, done=True)


class TestVeil(unittest.TestCase):
    def test_no_name_goes_in_wherever_it_stands(self) -> None:
        client = _Client(content="好")
        form = {"type": "object", "properties": {"to": {"type": "string", "enum": ["弟弟（陈小龙）", "妈妈（陈秀英）"]}}}
        call = {"function": {"name": "tell", "arguments": {"to": "弟弟（陈小龙）"}}}
        messages = [{"role": "user", "content": "叫小龙和 jan 下来"}, {"role": "assistant", "content": "", "tool_calls": [call]}]
        Veil(NAMES, "叫小龙下来").ask_now(client, model="m", messages=messages, tools=[{"function": {"name": "tell", "parameters": form}}])
        sent = json.dumps(client.asked, ensure_ascii=False)
        self.assertNotRegex(sent, "小龙|秀英|(?i:jan)")
        self.assertIn("叫二少爷和 二少爷 下来", sent)
        self.assertIn("弟弟（二少爷）", sent)
        self.assertEqual(messages[0]["content"], "叫小龙和 jan 下来")  # what is stored stays as it was

    def test_a_choice_and_the_own_words_come_back(self) -> None:
        form = {"type": "object", "properties": {"to": {"type": "string", "enum": ["妈妈（陈秀英）", "全家"]}, "words": {"type": "string"}}}
        given = {"to": "妈妈（夫人）", "words": "二少爷发烧了"}
        client = _Client(tool_calls=[{"function": {"name": "tell", "arguments": given}}])
        veil = Veil(NAMES, "跟我妈说小龙发烧了")
        answer = veil.ask_now(client, messages=[], tools=[{"function": {"name": "tell", "parameters": form}}])
        self.assertEqual(answer.message.tool_calls[0].function.arguments, {"to": "妈妈（陈秀英）", "words": "小龙发烧了"})
        client = _Client(content=json.dumps(given, ensure_ascii=False))
        answer = veil.ask_now(client, messages=[], format=form)
        self.assertEqual(json.loads(answer.message.content), {"to": "妈妈（陈秀英）", "words": "小龙发烧了"})

    def test_a_title_inside_another_title_stays_whole(self) -> None:
        names = {**NAMES, "阿明": "少爷"}
        client = _Client(tool_calls=[{"function": {"name": "tell", "arguments": {"words": "少爷和二少爷都回来了"}}}])
        answer = Veil(names, "跟我妈说阿明和弟弟都回来了").ask_now(client, messages=[])
        self.assertEqual(answer.message.tool_calls[0].function.arguments, {"words": "阿明和二少爷都回来了"})

    def test_an_answer_in_words_keeps_the_title(self) -> None:
        self.assertEqual(Veil(NAMES, "小龙呢").ask_now(_Client(content="二少爷在家"), messages=[]).message.content, "二少爷在家")
        self.assertEqual(Veil(NAMES).over("小龙浴室的灯"), "二少爷浴室的灯")

    def test_a_month_is_no_person(self) -> None:
        client = _Client(content="好")
        for said in ("5 Jan 看牙", "bil Jan 2026", "January holiday"):
            Veil(NAMES).ask_now(client, messages=[{"role": "user", "content": said}])
            self.assertEqual(client.asked["messages"][0]["content"], said)

    def test_without_titles_nothing_is_touched(self) -> None:
        client, messages = _Client(content="好"), [{"role": "user", "content": "小龙"}]
        Veil().ask_now(client, messages=messages)
        self.assertIs(client.asked["messages"], messages)


if __name__ == "__main__":
    unittest.main()
