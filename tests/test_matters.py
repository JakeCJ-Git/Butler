"""Unfinished matters, without the model."""

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentscope.message import AssistantMsg, TextBlock, UserMsg
from agentscope.state import AgentState

from butler import matters
from butler.agent_core import AgentScopeController, LocalModel, Session, SessionStore

NOW = datetime(2026, 12, 22, 14, 10)


def _matter(tool: str, at: datetime = NOW, **args: object) -> dict:
    return {"tool": tool, "missing": "时间", "args": args, "at": at.isoformat()}


class TestMatters(unittest.TestCase):
    def test_two_open_matters_survive_a_restart(self) -> None:
        kept = [_matter("reminder", text="交水费"), _matter("tell", to=["小芳"])]
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "s.db")
            store = SessionStore(path)
            store.save("c", "阿明", Session(AgentState(), {matters.OPEN: kept}))
            store.close()
            store = SessionStore(path)
            self.assertEqual(store.load("c", "阿明").entries[matters.OPEN], kept)
            store.close()

    def test_an_old_one_is_gone(self) -> None:
        new = _matter("tell", NOW + timedelta(hours=2))
        old = _matter("reminder")
        self.assertEqual(matters.alive([old, new], NOW + timedelta(hours=2, minutes=1)), [new])

    def test_what_was_said_is_kept_and_another_order_is_not_taken_for_it(self) -> None:
        bank = _matter("reminder", action="add", text="打给银行")
        self.assertIs(matters.take([bank], "reminder", {"when": "八点"}), bank)
        self.assertIsNone(matters.take([bank], "reminder", {"text": "倒垃圾"}))
        self.assertEqual(matters.merge(bank, {"when": "八点", "text": ""})["text"], "打给银行")

    def test_what_was_said_about_a_dropped_matter_leaves_the_conversation(self) -> None:
        order, asked = UserMsg("阿明", "提醒我打给银行"), AssistantMsg("Butler", "几点？")
        lamp, done = UserMsg("阿明", "开灯"), AssistantMsg("Butler", "开好了。")
        done.content = [*done.content, TextBlock(text="对了，银行那件还缺时间。")]
        session = Session(AgentState(context=[order, asked, lamp, done]))
        AgentScopeController._forget(session, [{"turns": [order.id, asked.id], "line": "对了，银行那件还缺时间。"}])
        self.assertEqual([m.get_text_content() for m in session.state.context], ["开灯", "开好了。"])

    def test_the_first_question_is_the_old_one_when_nothing_is_open(self) -> None:
        asked: list = []

        async def chat(**request: object) -> SimpleNamespace:
            asked.append(request["messages"])
            return SimpleNamespace(message=SimpleNamespace(content="A"))

        model = LocalModel(model="m", base_url="http://127.0.0.1:1", num_ctx=8192, keep_alive="1m")
        model.client = SimpleNamespace(chat=chat)
        asyncio.run(model.intents("开灯", ["home"]))
        self.assertEqual(asked[0][1]["content"], "开灯")
        self.assertNotIn("answering", asked[0][0]["content"])
        self.assertFalse(model.dropping)


if __name__ == "__main__":
    unittest.main()
