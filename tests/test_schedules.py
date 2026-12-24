"""Devices that switch at a set time: read back first, kept in Home Assistant, ended by Home Assistant."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatResponse, ChatUsage

from butler.agent_core import AgentScopeController, LocalModel, SessionStore
from butler.agent_tools import CHANGE_SAVE, INTENTS, ButlerTools, for_one_decision
from butler.controller import ButlerConfig
from butler.ha_client import HAClient, HAConnectionError
from butler.home_devices import HomeDeviceRecord
from butler.reminders import TZ_PLUS8
from butler.schedules import ScheduleService, ScheduleStore, as_automation, register_schedule_tools
from butler.time_reader import TimeReader, on_schedule, say_schedule
from tests.test_agent_home import _HomeFixture
from tests.test_feature6_home_devices import _TEST_TOKEN

NOW = datetime(2026, 12, 22, 14, 10)  # a Tuesday


class HomeWithAutomations(HAClient):
    """Keeps automations the way Home Assistant's editor does, on top of a pretend home."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.automations: dict[str, dict[str, Any]] = {"1700000000000": {"alias": "家里原来的", "triggers": [], "conditions": [], "actions": []}}
        self.off: set[str] = set()
        self.loses = False  # says yes, and does not keep it
        self.down = False

    def get_states(self) -> list[dict[str, Any]]:
        entities = [
            {"entity_id": f"automation.a_{i}", "state": "off" if i in self.off else "on", "attributes": {"id": i, "friendly_name": a["alias"]}}
            for i, a in self.automations.items()
        ]
        return [*super().get_states(), *entities]

    def call_service(self, domain: str, service: str, data: dict[str, Any] | None = None) -> Any:
        if domain != "automation":
            return super().call_service(domain, service, data)
        number = str((data or {})["entity_id"]).removeprefix("automation.a_")
        (self.off.add if service == "turn_off" else self.off.discard)(number)
        return []

    def get_automation(self, automation_id: str) -> dict[str, Any] | None:
        found = self.automations.get(automation_id)
        return {"id": automation_id, **found} if found else None

    def save_automation(self, automation_id: str, config: dict[str, Any]) -> None:
        if self.down:
            raise HAConnectionError("down")
        if not self.loses:
            self.automations[automation_id] = config

    def delete_automation(self, automation_id: str) -> None:
        del self.automations[automation_id]

    def mine(self) -> list[dict[str, Any]]:
        return [a for i, a in self.automations.items() if i.startswith("butler_")]


class TestReadingSchedules(unittest.TestCase):
    def test_forms_become_dates(self) -> None:
        days = ["星期一", "星期二", "星期三", "星期四", "星期五"]
        for form, said in (
            ({"几点": "晚上11:00", "重复": "每天"}, "每天 23:00"),
            ({"几点": "早上7:00", "重复": "每天"}, "每天 07:00，从12月23日（周三，明天）开始"),
            ({"几点": "早上8:00", "重复": "每两天"}, "每两天 08:00，从12月23日（周三，明天）开始"),
            ({"几点": "晚上11:00", "做几次": 3}, "每天 23:00，到12月24日（周四，后天）为止"),
            ({"几点": "晚上11:00", "重复": "每天", "做到哪天": "星期日"}, "每天 23:00，到12月27日（周日）为止"),
            ({"几点": "早上7:00", "每逢": days}, "每星期的星期一、二、三、四、五 07:00"),
            ({"几点": "晚上12:00", "每逢": ["星期五"]}, "每星期的星期五 晚上12点"),
            ({"几点": "早上7:00", "每逢": ["星期一", "星期四"], "做几次": 3}, "每星期的星期一、四 07:00，到12月31日（周四）为止"),
            ({"过多久以后": {"分钟": 30}}, "12月22日（周二，今天）14:40，只做一次"),
            ({"几点": "早上6:00", "做几次": 1, "做到哪天": "明天"}, "12月23日（周三，明天）06:00，只做一次"),
            ({"哪天": "31号", "几点": "早上9:00", "重复": "每月"}, "每月31号 09:00"),
        ):
            with self.subTest(form=form):
                self.assertEqual(say_schedule(on_schedule(dict(form), NOW), NOW), said)

    def test_without_an_hour_or_in_the_past_there_is_none(self) -> None:
        for form in ({}, {"重复": "每天"}, {"过多久以后": {"分钟": 0}}, {"哪天": "今天", "几点": "早上8:00"}):
            with self.subTest(form=form):
                self.assertIsNone(on_schedule(dict(form), NOW))


class TestSchedules(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.home = _HomeFixture(folder.name)
        self.addCleanup(self.home.close)
        self.now = NOW
        self.ha = HomeWithAutomations(self.home.ha.base_url, _TEST_TOKEN, timeout=2.0)
        self.store = ScheduleStore(self.home.db_path)
        self.addCleanup(self.store.close)
        self.backend = self.home.backend
        self.service = ScheduleService(
            store=self.store, backend=self.backend, home=self.home.service, ha_client=self.ha,
            now_fn=lambda: self.now, confirm_timeout_seconds=0.4,
        )
        register_schedule_tools(self.backend, self.service)
        self.form: dict[str, Any] = {"几点": "晚上11:00", "重复": "每天"}
        self.tools = ButlerTools(self.backend, lambda: self.now, TimeReader(lambda messages, form: dict(self.form)))
        self.entries: dict[str, Any] = {}
        self.device = self.home.store.list_devices()

    def ask(self, **order: Any) -> dict[str, Any]:
        self.tools.drafts = []
        self.backend.current_goal = "每晚十一点关灯"
        return self.tools.run("schedule", {"when": "每晚十一点", "room": "大厅", "device": "灯带", "action": "off", **order}, self.entries)

    def agree(self, answer: str = "对") -> dict[str, Any]:
        return self.tools.run("schedule_save", {"answer": answer}, self.entries)

    def manage(self, action: str, **more: Any) -> dict[str, Any]:
        return self.tools.run("schedule_manage", {"action": action, **more}, self.entries)

    def names(self) -> list[str]:
        return [t["name"] for t in self.tools.available(self.entries)]

    def test_read_back_first_and_kept_only_after_a_yes(self) -> None:
        self.assertNotIn("schedule_save", self.names())
        self.assertIn("每天 23:00：", self.ask()["read_back"])
        self.assertEqual(self.ha.mine(), [])
        self.assertIn("schedule_save", self.names())
        self.assertTrue(self.agree()["ok"])
        [kept] = self.ha.mine()
        self.assertEqual(kept["triggers"], [{"trigger": "time", "at": "23:00:00"}])
        self.assertEqual(kept["actions"][0]["action"], "light.turn_off")
        self.assertEqual(kept["actions"][0]["target"], {"entity_id": ["light.hall_strip"]})
        self.assertNotIn("schedule_save", self.names())

    def test_a_no_keeps_nothing(self) -> None:
        self.ask()
        self.assertTrue(self.agree("不要")["ok"])
        self.assertEqual((self.ha.mine(), self.store.all()), ([], []))

    def test_a_correction_replaces_what_was_read_back(self) -> None:
        self.ask()
        self.form = {"几点": "晚上11:30", "重复": "每天"}
        self.ask()
        self.agree()
        self.assertEqual([a["triggers"][0]["at"] for a in self.ha.mine()], ["23:30:00"])

    def test_nothing_is_switched_now(self) -> None:
        before = dict(self.home.ha.states["light.hall_strip"])
        self.ask(action="on")
        self.agree()
        self.assertEqual(self.home.ha.states["light.hall_strip"], before)

    def test_without_an_hour_it_asks(self) -> None:
        self.form = {"重复": "每天"}
        self.assertIn("几点", self.ask()["missing"])
        self.assertNotIn("schedule_save", self.names())

    def test_it_says_so_when_home_assistant_did_not_keep_it(self) -> None:
        self.ha.loses = True
        self.ask()
        self.assertFalse(self.agree()["ok"])
        self.ha.loses, self.ha.down = False, True
        self.ask()
        self.assertFalse(self.agree()["ok"])
        self.assertEqual(self.manage("look")["schedules"], "还没有定时")

    def test_change_the_time_pause_resume_cancel(self) -> None:
        self.ask()
        self.agree()
        self.form = {"几点": "晚上10:30"}
        [changed] = self.manage("change_time", when="十点半")["schedules"]
        self.assertTrue(changed.startswith("每天 22:30"), changed)
        self.assertEqual(self.ha.mine()[0]["triggers"][0]["at"], "22:30:00")
        self.assertTrue(self.manage("pause", which=[changed])["ok"])
        self.assertEqual(self.manage("look")["schedules"][0]["now"], "暂停中")
        self.assertTrue(self.manage("resume", which=[changed])["ok"])
        self.assertEqual(self.manage("look")["schedules"][0]["now"], "开着")
        self.assertTrue(self.manage("cancel", which=["全部"])["ok"])
        self.assertEqual((self.ha.mine(), self.store.all()), ([], []))
        self.assertIn("1700000000000", self.ha.automations)

    def test_automations_it_did_not_make_are_out_of_reach(self) -> None:
        self.assertFalse(self.backend.execute("automation_manage", {"action": "delete", "id": "1700000000000"})["ok"])
        self.assertIn("1700000000000", self.ha.automations)

    def test_ended_ones_are_cleared_away_the_day_after(self) -> None:
        self.form = {"几点": "晚上11:00", "做几次": 2}
        self.ask()
        self.agree()
        self.now = NOW + timedelta(days=1, hours=9, minutes=49)  # 23:59 of the last day
        self.service.tidy()
        self.assertEqual(len(self.ha.mine()), 1)
        self.now = NOW + timedelta(days=2)
        self.service.tidy()
        self.assertEqual((self.ha.mine(), self.store.all()), ([], []))

    def test_it_stops_when_its_maker_may_no_longer_use_the_device(self) -> None:
        self.ask()
        self.agree()
        self.service.tidy()
        self.assertEqual(self.ha.off, set())
        self.home.people.update_person("p_owner", role="security")
        self.service.tidy()
        self.assertEqual(len(self.ha.off), 1)

    def test_when_it_ends_is_a_condition_inside_home_assistant(self) -> None:
        row = {"what": "", "targets": [{"entity_id": "light.a", "service": "light.turn_off"}, {"entity_id": "light.b", "service": "light.turn_off"}],
               "first": "2026-12-22T23:00:00", "repeat": {"freq": "daily", "interval": 1}, "last": "2026-12-24T23:00:00"}
        made = as_automation(row, "x")
        self.assertEqual([c["value_template"] for c in made["conditions"]], [
            "{{ now().date().isoformat() >= '2026-12-22' }}", "{{ now().date().isoformat() <= '2026-12-24' }}"])
        self.assertEqual(made["actions"][0]["target"]["entity_id"], ["light.a", "light.b"])
        weekly = as_automation({**row, "repeat": {"freq": "weekly", "interval": 1, "days": [5, 6]}, "last": None}, "x")
        self.assertEqual(weekly["conditions"][0], {"condition": "time", "weekday": ["sat", "sun"]})

    def test_own_room_devices_sound_natural_and_summarize_a_whole_kind(self) -> None:
        with self.home.ha.lock:
            self.home.ha.states["light.study_strip"] = {
                "entity_id": "light.study_strip",
                "state": "off",
                "attributes": {"friendly_name": "房间灯带", "supported_color_modes": ["onoff"]},
            }
            self.home.ha.areas["light.study_strip"] = "书房"
        self.home.store.upsert_device(HomeDeviceRecord("light.study_strip", "light", "房间灯带", (), "书房", "personal", "p_owner"))
        self.form = {"几点": "晚上11:00", "重复": "每天"}
        r = self.ask(room="房间", device="灯带", action="off")
        self.assertEqual(r["read_back"], "每天 23:00：您房间的灯带关闭")
        self.assertNotIn("对方自己的房间", r["read_back"])

        for i in range(1, 6):
            eid, name = f"light.study_{i}", f"房间灯{i}"
            with self.home.ha.lock:
                self.home.ha.states[eid] = {"entity_id": eid, "state": "on", "attributes": {"friendly_name": name, "supported_color_modes": ["onoff"]}}
                self.home.ha.areas[eid] = "书房"
            self.home.store.upsert_device(HomeDeviceRecord(eid, "light", name, (), "书房", "personal", "p_owner"))
        all_lights = self.ask(room="书房", device="灯", action="off")
        self.assertEqual(all_lights["read_back"], "每天 23:00：您房间的 7 盏灯关闭")
        part_lights = self.ask(room="书房", device="灯", action="off", keep="房间灯带")
        self.assertNotIn("7 盏灯", part_lights["read_back"])
        self.assertIn("您房间的台灯", part_lights["read_back"])

    def test_missing_hour_preserves_every_day_when_answered_next_turn(self) -> None:
        self.backend.current_goal = "每天关大厅顶灯"
        self.form = {"重复": "每天"}
        miss = self.tools.run("schedule", {"when": "每天", "room": "大厅", "device": "顶灯", "action": "off"}, self.entries)
        self.assertIn("几点", miss["missing"])

        self.backend.current_goal = "十一点"
        self.form = {"几点": "11:00"}
        # Even if the model re-copied "每天" into when, the answer's hour + saved repeat survive.
        got = self.tools.run("schedule", {"when": "每天", "room": "大厅", "device": "顶灯", "action": "off"}, self.entries)
        self.assertEqual(got["read_back"], "每天 23:00：大厅顶灯关闭")

    def _scripted_core(self, replies: list[Any], forms: dict[str, dict[str, Any]]) -> AgentScopeController:
        async def fake_call(model: Any, name: str, messages: list, *args: Any, **kw: Any) -> ChatResponse:
            nxt = replies.pop(0)
            blocks = [TextBlock(text=nxt)] if isinstance(nxt, str) else [
                ToolCallBlock(id=f"c{i}", name=call[0], input=json.dumps(call[1], ensure_ascii=False))
                for i, call in enumerate(nxt, 1)
            ]
            if len(blocks) > 1:
                model.orders = max(model.orders, len(blocks))
            return ChatResponse(content=blocks, is_last=True, usage=ChatUsage(input_tokens=50, output_tokens=5, time=0.05))

        def fake_fill(model: Any, messages: list[dict[str, str]], form: dict[str, Any]) -> dict[str, Any]:
            return dict(forms.get(messages[-1]["content"], {}))

        for attr, fake in (
            ("_call_api", fake_call),
            ("intents", AsyncMock(return_value=[])),
            ("choose_one", AsyncMock(return_value="A")),
            ("meaning", AsyncMock(return_value="对")),
            ("fill", fake_fill),
        ):
            p = patch.object(LocalModel, attr, fake)
            p.start()
            self.addCleanup(p.stop)
        core = AgentScopeController(
            ButlerConfig(model="scripted"),
            self.backend,
            SessionStore(str(self.home.db_path)),
            now_fn=lambda: self.now.replace(tzinfo=TZ_PLUS8),
        )
        self.addCleanup(core.close)
        return core

    def test_read_back_and_final_answer_always_match_what_is_stored(self) -> None:
        core = self._scripted_core(
            [
                [("schedule", {"when": "明天早上六点", "room": "大厅", "device": "顶灯", "action": "on"})],
                "好的，明天六点半帮您开大厅顶灯，对吗？",
                "好的，不要了。",
                [("schedule", {"when": "每晚十一点", "room": "大厅", "device": "顶灯", "action": "off"})],
                "每天 23:00：大厅顶灯关闭，对吗？",
                [("schedule", {"when": "每天 23:30", "room": "没说", "device": "没说", "action": "off"})],
                "每天 23:30：大厅顶灯关闭，对吗？",
                [("schedule_save", {"answer": "对"})],
                "好的，已经帮您存好每天 23:00 关大厅顶灯。",
            ],
            {
                "明天早上六点开大厅顶灯": {"哪天": "明天", "几点": "早上6:00"},
                "每晚十一点关大厅顶灯": {"几点": "晚上11:00", "重复": "每天"},
                "改成十一点半": {"几点": "11:30"},
            },
        )
        t1 = core.run("明天早上六点开大厅顶灯", caller="阿明", chat_type="dm")
        self.assertIn("06:00", t1.final_output)
        self.assertNotIn("六点半", t1.final_output)
        self.assertEqual(self.ha.mine(), [])

        core.run("不要", caller="阿明", chat_type="dm")
        self.assertEqual(self.tools.run("schedule_save", {"answer": "要改"}, self.entries)["ok"], False)
        core.run("每晚十一点关大厅顶灯", caller="阿明", chat_type="dm")
        self.assertNotIn("schedule_manage", [t["name"] for t in core.tools.available(core.sessions.load("1@c.us", "阿明").entries)])
        t3 = core.run("改成十一点半", caller="阿明", chat_type="dm")
        self.assertIn("每天 23:30：大厅顶灯关闭", t3.final_output)
        t4 = core.run("对", caller="阿明", chat_type="dm")
        self.assertIn("23:30", t4.final_output)
        self.assertNotIn("23:00", t4.final_output)
        self.assertEqual([a["triggers"][0]["at"] for a in self.ha.mine()], ["23:30:00"])

    def test_changing_one_schedule_keeps_others_and_uses_moved_time(self) -> None:
        self.form = {"几点": "晚上11:00", "重复": "每天"}
        self.ask(room="大厅", device="顶灯", action="off")
        self.agree()
        self.ask(room="大厅", device="空调", action="off")
        self.agree()
        core = self._scripted_core(
            [
                [("schedule_manage", {"action": "change_time", "which": ["每天 23:00：大厅顶灯关闭"], "when": "每天 23:30：大厅顶灯关闭"})],
                "已经帮您把大厅顶灯改到每天 23:30 了。",
            ],
            {"把十一点关大厅顶灯的定时改到十点半": {"几点": "10:30"}},
        )
        trace = core.run("把十一点关大厅顶灯的定时改到十点半", caller="阿明", chat_type="dm")
        self.assertIn("每天 22:30：大厅顶灯关闭", trace.final_output)
        self.assertNotIn("23:30", trace.final_output)
        times = {a["actions"][0]["target"]["entity_id"][0]: a["triggers"][0]["at"] for a in self.ha.mine()}
        self.assertEqual(times, {"light.hall_ceiling": "22:30:00", "climate.hall_ac": "23:00:00"})

    def test_two_times_in_one_sentence_keep_their_own_hours_and_repeat(self) -> None:
        core = self._scripted_core(
            [
                [
                    ("schedule", {"when": "每天晚上十一点", "room": "大厅", "device": "顶灯", "action": "off"}),
                    ("schedule", {"when": "早上六点", "room": "大厅", "device": "顶灯", "action": "on"}),
                ],
                "确认一下？",
            ],
            {
                "每天晚上十一点": {"几点": "晚上11:00", "重复": "每天"},
                "早上六点": {"几点": "早上6:00"},
            },
        )
        trace = core.run("每天晚上十一点关大厅顶灯，早上六点开大厅顶灯", caller="阿明", chat_type="dm")
        self.assertIn("每天 23:00：大厅顶灯关闭", trace.final_output)
        self.assertIn("每天 06:00", trace.final_output)
        self.assertIn("大厅顶灯打开", trace.final_output)

    def test_shown_own_room_resolves_and_failed_correction_drops_old_draft(self) -> None:
        self.form = {"几点": "晚上11:00", "重复": "每天"}
        first = self.tools.run("schedule", {"when": "每晚十一点", "room": "您房间", "device": "台灯", "action": "off"}, self.entries)
        self.assertEqual(first["read_back"], "每天 23:00：您房间的台灯关闭")

        self.form = {}
        self.tools.drafts = []
        bad = self.tools.run("schedule", {"when": "明年", "room": "您房间", "device": "台灯", "action": "off"}, self.entries)
        self.assertIn("missing", bad)
        saved = self.tools.run("schedule_save", {"answer": "对"}, self.entries)
        self.assertEqual(saved.get("saved"), None)
        self.assertEqual(self.ha.mine(), [])

    def test_two_times_with_several_orders_shares_repeat_without_repeat_count(self) -> None:
        core = self._scripted_core(
            [
                [
                    ("schedule", {"when": "早上六点", "room": "大厅", "device": "顶灯", "action": "off"}),
                    ("schedule", {"when": "晚上十点", "room": "大厅", "device": "顶灯", "action": "on"}),
                ],
                "确认一下？",
            ],
            {
                "每天早上六点关大厅顶灯，晚上十点开大厅顶灯": {"几点": "早上6:00", "重复": "每天", "做几次": 2},
                "早上六点": {"几点": "早上6:00"},
                "晚上十点": {"几点": "晚上10:00"},
            },
        )
        trace = core.run("每天早上六点关大厅顶灯，晚上十点开大厅顶灯", caller="阿明", chat_type="dm")
        self.assertNotIn("为止", trace.final_output)
        self.assertIn("每天 06:00", trace.final_output)
        self.assertIn("每天 22:00", trace.final_output)

    def test_timed_switching_is_no_kind_of_its_own_in_the_first_question(self) -> None:
        self.assertFalse({"schedule", "schedule_manage", "schedule_save"} & set(INTENTS))

        seen_prompts: list[str] = []

        async def fake_chat(**request: Any) -> Any:
            sys_msg = request["messages"][0]["content"]
            seen_prompts.append(sys_msg)
            if len(seen_prompts) == 1:
                tags = json.loads(sys_msg.split("tag list:\n", 1)[1].splitlines()[0])
                letter = next(k for k, v in tags.items() if v == INTENTS["home"])
            else:
                tags = json.loads(sys_msg.split("fits best:\n", 1)[1].splitlines()[0])
                letter = next(k for k, v in tags.items() if "新定一条定时" in v)
            return SimpleNamespace(message=SimpleNamespace(content=letter))

        offered_tools: list[str] = []

        async def fake_call(model: Any, name: str, messages: list, tools: list | None = None, tool_choice: Any = None, **kw: Any) -> ChatResponse:
            if not offered_tools and tool_choice is not None:
                offered_tools.extend(tool_choice.tools or [])
            return ChatResponse(content=[TextBlock(text="好的。")], is_last=True, usage=ChatUsage(input_tokens=20, output_tokens=5, time=0.05))

        with patch.object(LocalModel, "_call_api", fake_call):
            core = AgentScopeController(
                ButlerConfig(model="scripted"),
                self.backend,
                SessionStore(str(self.home.db_path)),
                now_fn=lambda: self.now.replace(tzinfo=TZ_PLUS8),
            )
            self.addCleanup(core.close)
            core._model.client = SimpleNamespace(chat=fake_chat)
            core.run("晚上十一点开大厅顶灯", caller="阿明", chat_type="dm")

        self.assertEqual(len(seen_prompts), 2)
        for hidden in ("定时", "schedule"):
            self.assertNotIn(hidden, seen_prompts[0])
        self.assertIn(INTENTS["home"], seen_prompts[0])
        self.assertIn(INTENTS["home_look"], seen_prompts[0])
        self.assertEqual(offered_tools, ["schedule"])

    def test_what_was_decided_is_not_decided_again_in_the_form(self) -> None:
        form = {"type": "function", "function": {"name": "schedule_save", "parameters": CHANGE_SAVE["input_schema"]}}
        sent = for_one_decision(form, "不要")["function"]["parameters"]
        self.assertEqual((sent["properties"]["answer"]["enum"], sent["required"]), (["不要"], ["answer"]))
        self.assertEqual(CHANGE_SAVE["input_schema"]["properties"]["answer"]["enum"], ["对", "不要"])

    def test_waiting_schedule_routes_confirmation_and_existing_manage(self) -> None:
        self.form = {"几点": "晚上11:00", "重复": "每天"}
        self.ask(room="大厅", device="顶灯", action="off")
        self.agree()

        prompts: list[str] = []
        offered: list[list[str]] = []

        async def fake_chat(**request: Any) -> Any:
            sys_msg = request["messages"][0]["content"]
            if "tag list:\n" in sys_msg or "fits best:\n" in sys_msg:  # the rest asks what a reply means
                prompts.append(sys_msg)
            if "tag list:\n" in sys_msg:
                tags = json.loads(sys_msg.split("tag list:\n", 1)[1].splitlines()[0])
                letter = next(k for k, v in tags.items() if v == INTENTS["home"])
            elif "fits best:\n" not in sys_msg:  # what the reply means
                letter = "对"
            else:
                tags = json.loads(sys_msg.split("fits best:\n", 1)[1].splitlines()[0])
                want = ("同意刚才念的定时",) if len(offered) == 1 else (("操作已有的定时",) if len(offered) == 2 else ("新定一条定时",))
                letter = next(k for k, v in tags.items() if any(w in v for w in want))
            return SimpleNamespace(message=SimpleNamespace(content=letter))

        async def fake_call(model: Any, name: str, messages: list, tools: list | None = None, tool_choice: Any = None, **kw: Any) -> ChatResponse:
            if tool_choice is not None and tool_choice.mode == "required":
                offered.append(list(tool_choice.tools or []))
                if offered[-1] == ["schedule"]:
                    call = ToolCallBlock(id="s1", name="schedule", input='{"when": "明天八点", "room": "大厅", "device": "顶灯", "action": "on"}')
                    return ChatResponse(content=[call], is_last=True, usage=ChatUsage(input_tokens=20, output_tokens=5, time=0.05))
                if offered[-1] == ["schedule_save"]:
                    call = ToolCallBlock(id="s2", name="schedule_save", input='{"answer": "对"}')
                    return ChatResponse(content=[call], is_last=True, usage=ChatUsage(input_tokens=20, output_tokens=5, time=0.05))
            return ChatResponse(content=[TextBlock(text="好了。")], is_last=True, usage=ChatUsage(input_tokens=20, output_tokens=5, time=0.05))

        with patch.object(LocalModel, "_call_api", fake_call), patch.object(
            LocalModel, "fill", lambda self, msgs, form: {"哪天": "明天", "几点": "早上8:00"}
        ):
            core = AgentScopeController(
                ButlerConfig(model="scripted"),
                self.backend,
                SessionStore(str(self.home.db_path)),
                now_fn=lambda: self.now.replace(tzinfo=TZ_PLUS8),
            )
            self.addCleanup(core.close)
            core._model.client = SimpleNamespace(chat=fake_chat)
            core.run("明天八点开大厅顶灯", caller="阿明", chat_type="dm")
            core.run("对", caller="阿明", chat_type="dm")
            core.run("取消所有定时", caller="阿明", chat_type="dm")

        self.assertEqual(offered, [["schedule"], ["schedule_save"], ["schedule_manage"]])
        self.assertIn("同意刚才念的定时", prompts[2])

    def test_a_new_hour_is_read_from_what_was_said_before_one_that_was_worked_out(self) -> None:
        self.backend.current_goal, self.tools.several_orders = "把十一点关大厅顶灯的定时改到十点半", True
        self.assertEqual("把十一点关大厅顶灯的定时改到十点半", self.tools._words_about_time({"when": "每天 23:30"}, True)[0])
        self.assertEqual("十点半", self.tools._words_about_time({"when": "十点半"}, True)[0])


if __name__ == "__main__":
    unittest.main()
