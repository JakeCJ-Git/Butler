"""End-to-end conversations for device schedules against the real model.

Usage: python -m exams.schedule_talk [base_url] [model] [case numbers]
"""

from __future__ import annotations

import re
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from butler.agent_core import AgentScopeController, SessionStore
from butler.calendars import CalendarService, CalendarStore, register_calendar_tools
from butler.controller import ButlerConfig
from butler.ha_client import HAClient
from butler.home_devices import HomeDeviceRecord
from butler.lists import ListStore, register_list_tool
from butler.memories import MemoryStore, register_memory_tool
from butler.message_store import MessageStore
from butler.permissions import PermissionStore
from butler.relay import RelayService, RelayStore, register_relay_tool
from butler.reminders import TZ_PLUS8, ReminderStore, register_reminder_tool
from butler.schedules import ScheduleService, ScheduleStore, register_schedule_tools, schedule_of
from butler.time_reader import say_schedule
from exams import MODEL, URL
from tests.test_agent_home import _HomeFixture
from tests.test_feature4_calendar import _TEST_TOKEN as _CAL_TOKEN
from tests.test_feature4_calendar import _FakeHACalendarServer
from tests.test_feature6_home_devices import _TEST_TOKEN
from tests.test_schedules import HomeWithAutomations

NOW = datetime(2026, 12, 22, 14, 10, tzinfo=TZ_PLUS8)  # Tuesday
WORKDAYS, WEEKEND = [0, 1, 2, 3, 4], [5, 6]


class _Phone:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_text(self, chat_id: str, text: str) -> dict[str, str]:
        self.sent.append((chat_id, text))
        return {"id": f"m{len(self.sent)}"}

    def delete_message(self, chat_id: str, message_id: str) -> None:
        return None

    def lookup_phone(self, phone_id: str) -> str:
        return "77@lid" if "60120000002" in phone_id else ""


@dataclass
class _World:
    fx: _HomeFixture
    ha: HomeWithAutomations
    schedules: ScheduleStore
    reminders: ReminderStore
    calendars: CalendarStore
    cal_ha: _FakeHACalendarServer
    lists: ListStore
    memories: MemoryStore
    relays: RelayStore
    messages: MessageStore
    perms: PermissionStore
    phone: _Phone
    ctrl: AgentScopeController
    tmp: tempfile.TemporaryDirectory[str]

    def close(self) -> None:
        for item in (
            self.ctrl,
            self.schedules,
            self.reminders,
            self.calendars,
            self.cal_ha,
            self.lists,
            self.memories,
            self.relays,
            self.messages,
            self.perms,
            self.fx,
        ):
            item.close()
        self.tmp.cleanup()


def _make_world(base_url: str, model: str, extra_devs: tuple[tuple[HomeDeviceRecord, dict[str, Any]], ...] = ()) -> _World:
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    fx = _HomeFixture(tmp.name)
    fx.people.bind("60120000001@c.us", "p_owner")
    fx.people.bind("60120000002@c.us", "p_fam")
    ha = HomeWithAutomations(fx.ha.base_url, _TEST_TOKEN, timeout=2.0)
    schedules = ScheduleStore(fx.db_path)
    svc = ScheduleService(
        store=schedules, backend=fx.backend, home=fx.service, ha_client=ha, now_fn=lambda: NOW, confirm_timeout_seconds=0.4
    )
    register_schedule_tools(fx.backend, svc)

    for rec, state in extra_devs:
        with fx.ha.lock:
            fx.ha.states[rec.entity_id] = state
            fx.ha.areas[rec.entity_id] = rec.room
        fx.store.upsert_device(rec)

    perms = PermissionStore(fx.db_path)
    fx.backend.permission_store = perms
    reminders = ReminderStore(fx.db_path, now_fn=lambda: NOW)
    register_reminder_tool(fx.backend, reminders)
    cal_ha = _FakeHACalendarServer()
    calendars = CalendarStore(fx.db_path)
    calendars.set_family_calendar("calendar.family_home")
    calendars.set_person_calendar("p_owner", "calendar.person_a")
    calendars.set_person_calendar("p_fam", "calendar.person_b")
    register_calendar_tools(
        fx.backend, CalendarService(ha_client=HAClient(cal_ha.base_url, _CAL_TOKEN), calendar_store=calendars, backend=fx.backend, clock=lambda: NOW)
    )
    lists = ListStore(fx.db_path)
    register_list_tool(fx.backend, lists)
    memories = MemoryStore(fx.db_path)
    register_memory_tool(fx.backend, memories)
    relays = RelayStore(fx.db_path)
    messages = MessageStore(fx.db_path)
    phone = _Phone()
    register_relay_tool(
        fx.backend,
        RelayService(store=relays, backend=fx.backend, waha_client=phone, message_store=messages),
    )

    ctrl = AgentScopeController(
        ButlerConfig(model=model, base_url=base_url),
        fx.backend,
        SessionStore(str(fx.db_path)),
        now_fn=lambda: NOW,
    )
    return _World(fx, ha, schedules, reminders, calendars, cal_ha, lists, memories, relays, messages, perms, phone, ctrl, tmp)


def _stored_summary(world: _World) -> list[tuple[str, Any, str | None, tuple[tuple[str, str], ...]]]:
    out = []
    for row in world.schedules.all():
        sc = schedule_of(row)
        every = sc.repeat and (sc.repeat.get("days") or (sc.repeat["freq"] if sc.repeat["freq"] != "weekly" else [sc.first.weekday()]))
        targets = tuple(sorted((t["entity_id"], t["service"]) for t in row["targets"]))
        out.append((f"{sc.first:%m-%d %H:%M}", every, f"{sc.last:%m-%d %H:%M}" if sc.last else None, targets))
    return sorted(out)


def _ha_summary(world: _World) -> list[tuple[str, tuple[tuple[str, str], ...]]]:
    out = []
    for auto in world.ha.mine():
        at = auto["triggers"][0]["at"][:5]
        acts = tuple(sorted((eid, act["action"]) for act in auto["actions"] for eid in act["target"]["entity_id"]))
        out.append((at, acts))
    return sorted(out)


def _check_turn_readback(tr: Any, world: _World) -> str | None:
    now = NOW.replace(tzinfo=None)
    rows_by_id = {r["id"]: r for r in world.schedules.all()}
    for tc in tr.tool_calls:
        res = tc["result"]
        if tc["tool"] == "schedule" and res.get("read_back"):
            if res["read_back"] not in tr.final_output:
                return f"read_back missing from reply: {res['read_back']!r} not in {tr.final_output!r}"
        elif tc["tool"] == "schedule_save" and res.get("saved"):
            for item in res["saved"]:
                if item not in tr.final_output:
                    return f"saved missing from reply: {item!r} not in {tr.final_output!r}"
            stored = {f"{say_schedule(schedule_of(r), now)}：{r['what']}" for r in rows_by_id.values()}
            for item in res["saved"]:
                if item not in stored:
                    return f"saved {item!r} differs from stored {stored!r}"
        elif tc["tool"] == "schedule_manage" and res.get("ok") and isinstance(res.get("schedules"), list):
            items = [s["what"] if isinstance(s, dict) else s for s in res["schedules"]]
            for item in items:
                if item not in tr.final_output:
                    return f"managed item missing from reply: {item!r} not in {tr.final_output!r}"
            if res.get("did") == "change_time":
                stored = {f"{say_schedule(schedule_of(r), now)}：{r['what']}" for r in rows_by_id.values()}
                for item in items:
                    if item not in stored:
                        return f"changed {item!r} differs from stored {stored!r}"
    return None


@dataclass(frozen=True)
class Case:
    name: str
    turns: tuple[str, ...]
    check: Callable[[_World, list[Any]], str | None]
    allow_now_switch: bool = False
    extra_devs: tuple[tuple[HomeDeviceRecord, dict[str, Any]], ...] = ()


def _expand_stored(items: list[tuple[str, Any, str | None, tuple[tuple[str, str], ...]]]) -> list[tuple[str, Any, str | None, str, str]]:
    return sorted((first, repeat, last, eid, svc) for first, repeat, last, targets in items for eid, svc in targets)


def _expect_stored(*want: tuple[str, Any, str | None, tuple[tuple[str, str], ...]]) -> Callable[[_World, list[Any]], str | None]:
    expected = _expand_stored(list(want))

    def verify(world: _World, traces: list[Any]) -> str | None:
        got = _expand_stored(_stored_summary(world))
        if got != expected:
            return f"stored={got} != want={expected}"
        ha_want = sorted((w[0].split()[1], eid, svc) for w in want for eid, svc in w[3])
        ha_got = sorted((at, eid, svc) for at, acts in _ha_summary(world) for eid, svc in acts)
        if ha_got != ha_want:
            return f"ha={ha_got} != want={ha_want}"
        return None

    return verify


def _expect_none(extra: Callable[[_World, list[Any]], str | None] | None = None) -> Callable[[_World, list[Any]], str | None]:
    def verify(world: _World, traces: list[Any]) -> str | None:
        if world.ha.mine() or world.schedules.all():
            return f"unexpected schedule stored: {world.schedules.all()}"
        return extra(world, traces) if extra else None

    return verify


def _study_strip() -> tuple[tuple[HomeDeviceRecord, dict[str, Any]], ...]:
    return (
        (
            HomeDeviceRecord("light.study_strip", "light", "房间灯带", (), "书房", "personal", "p_owner"),
            {"entity_id": "light.study_strip", "state": "off", "attributes": {"friendly_name": "房间灯带", "supported_color_modes": ["onoff"]}},
        ),
    )


def _study_seven_lights() -> tuple[tuple[HomeDeviceRecord, dict[str, Any]], ...]:
    names = ["床头灯", "吸顶灯", "灯带", "壁灯", "射灯", "落地灯"]
    return tuple(
        (
            HomeDeviceRecord(f"light.study_{i}", "light", name, (), "书房", "personal", "p_owner"),
            {"entity_id": f"light.study_{i}", "state": "on", "attributes": {"friendly_name": name, "supported_color_modes": ["onoff"]}},
        )
        for i, name in enumerate(names, 1)
    )


def _check_reply_contains(*needles: str, forbid: tuple[str, ...] = ()) -> Callable[[_World, list[Any]], str | None]:
    def verify(world: _World, traces: list[Any]) -> str | None:
        text = "\n".join(t.final_output for t in traces)
        for n in needles:
            if n not in text:
                return f"missing {n!r} in replies"
        for f in forbid:
            if f in text:
                return f"forbidden {f!r} in replies"
        return None

    return verify


def _combine(*checks: Callable[[_World, list[Any]], str | None]) -> Callable[[_World, list[Any]], str | None]:
    def verify(world: _World, traces: list[Any]) -> str | None:
        for fn in checks:
            if err := fn(world, traces):
                return err
        return None

    return verify


CASES: list[Case] = [
    # 1-3: Once (ZH, EN, MS)
    Case("once_zh", ("今晚十一点关掉厨房灯", "对"), _expect_stored(("12-22 23:00", None, None, (("light.kitchen_strip", "light.turn_off"),)))),
    Case("once_en", ("turn on the hall curtain tomorrow morning at 8am", "yes"), _expect_stored(("12-23 08:00", None, None, (("cover.hall_curtain", "cover.open_cover"),)))),
    Case("once_ms", ("buka kipas ruang tamu esok pukul 9 pagi", "ya"), _expect_stored(("12-23 09:00", None, None, (("fan.hall_fan", "fan.turn_on"),)))),
    # 4-6: In a while (ZH, EN, MS)
    Case("while_zh", ("半个钟后关大厅风扇", "好"), _expect_stored(("12-22 14:40", None, None, (("fan.hall_fan", "fan.turn_off"),)))),
    Case("while_en", ("switch off the study desk lamp in 20 minutes", "yes"), _expect_stored(("12-22 14:30", None, None, (("light.study_desk", "light.turn_off"),)))),
    Case("while_ms", ("lagi 30 minit tutup lampu dapur", "ok"), _expect_stored(("12-22 14:40", None, None, (("light.kitchen_strip", "light.turn_off"),)))),
    # 7-9: Every day (ZH, EN, MS)
    Case("daily_zh", ("每天早上七点拉开大厅窗帘", "对"), _expect_stored(("12-23 07:00", "daily", None, (("cover.hall_curtain", "cover.open_cover"),)))),
    Case("daily_en", ("turn off the hall aircon every night at 11:30pm", "yes"), _expect_stored(("12-22 23:30", "daily", None, (("climate.hall_ac", "climate.turn_off"),)))),
    Case("daily_ms", ("setiap pagi pukul 6 buka lampu dapur", "betul"), _expect_stored(("12-23 06:00", "daily", None, (("light.kitchen_strip", "light.turn_on"),)))),
    # 10-12: Some weekdays (ZH, EN, MS)
    Case("weekdays_zh", ("工作日早上七点半开大厅灯", "对"), _expect_stored(("12-23 07:30", WORKDAYS, None, (("light.hall_ceiling", "light.turn_on"), ("light.hall_strip", "light.turn_on"))))),
    Case("weekdays_en", ("every Tuesday and Thursday at 8pm switch on the hall fan", "yes"), _expect_stored(("12-22 20:00", [1, 3], None, (("fan.hall_fan", "fan.turn_on"),)))),
    Case("weekend_ms", ("hujung minggu pukul 10 pagi buka langsir ruang tamu", "ya"), _expect_stored(("12-26 10:00", WEEKEND, None, (("cover.hall_curtain", "cover.open_cover"),)))),
    # 13-14: For a few days (ZH, EN)
    Case("few_days_zh", ("接下来三晚十点关大厅顶灯", "对"), _expect_stored(("12-22 22:00", "daily", "12-24 22:00", (("light.hall_ceiling", "light.turn_off"),)))),
    Case("few_days_en", ("for the next 4 days turn on the patio pump at 7am", "yes"), _expect_stored(("12-23 07:00", "daily", "12-26 07:00", (("switch.patio_pump", "switch.turn_on"),)))),
    # 15-16: Until a date (ZH, MS)
    Case("until_zh", ("每天晚上十一点关大厅空调，到星期六为止", "对"), _expect_stored(("12-22 23:00", "daily", "12-26 23:00", (("climate.hall_ac", "climate.turn_off"),)))),
    Case("until_ms", ("setiap hari pukul 5 petang buka kipas ruang tamu sampai hari Jumaat", "ya"), _expect_stored(("12-22 17:00", "daily", "12-25 17:00", (("fan.hall_fan", "fan.turn_on"),)))),
    # 17-18: Two times in one sentence (ZH, EN)
    Case(
        "two_times_zh",
        ("每天晚上十一点关大厅顶灯，早上六点开大厅顶灯", "对"),
        _expect_stored(
            ("12-22 23:00", "daily", None, (("light.hall_ceiling", "light.turn_off"),)),
            ("12-23 06:00", "daily", None, (("light.hall_ceiling", "light.turn_on"),)),
        ),
    ),
    Case(
        "two_times_en",
        ("every day at 10pm turn off the hall fan and at 7am turn it on", "yes"),
        _expect_stored(
            ("12-22 22:00", "daily", None, (("fan.hall_fan", "fan.turn_off"),)),
            ("12-23 07:00", "daily", None, (("fan.hall_fan", "fan.turn_on"),)),
        ),
    ),
    # 19-21: Several devices (ZH, EN, MS)
    Case(
        "several_zh",
        ("今晚十一点半把大厅的灯和冷气都关掉", "对"),
        _expect_stored(("12-22 23:30", None, None, (("climate.hall_ac", "climate.turn_off"), ("light.hall_ceiling", "light.turn_off"), ("light.hall_strip", "light.turn_off")))),
    ),
    Case(
        "several_en",
        ("tonight at 11pm switch off the living room lights and fan", "yes"),
        _expect_stored(("12-22 23:00", None, None, (("fan.hall_fan", "fan.turn_off"), ("light.hall_ceiling", "light.turn_off"), ("light.hall_strip", "light.turn_off")))),
    ),
    Case(
        "several_ms",
        ("pukul 11 malam ini tutup lampu dapur dan kipas ruang tamu", "ya"),
        _expect_stored(("12-22 23:00", None, None, (("fan.hall_fan", "fan.turn_off"), ("light.kitchen_strip", "light.turn_off")))),
    ),
    # 22-23: All but one device (ZH, EN)
    Case("except_zh", ("十一点关掉楼上的灯，走道灯留着", "对"), _expect_stored(("12-22 23:00", None, None, (("light.up_guest", "light.turn_off"),)))),
    Case("except_en", ("at 11pm turn off all living room lights except the strip", "yes"), _expect_stored(("12-22 23:00", None, None, (("light.hall_ceiling", "light.turn_off"),)))),
    # 24-25: Own room naming & summary (ZH)
    Case(
        "own_strip",
        ("晚上十一点关我房间的灯带", "对"),
        _combine(
            _expect_stored(("12-22 23:00", None, None, (("light.study_strip", "light.turn_off"),))),
            _check_reply_contains("您房间的灯带", forbid=("对方自己的房间", "房间灯带")),
        ),
        extra_devs=_study_strip(),
    ),
    Case(
        "own_7_lights",
        ("每晚十一点关我房间的灯", "对"),
        _combine(
            _expect_stored(("12-22 23:00", "daily", None, tuple((f"light.study_{i}", "light.turn_off") for i in range(1, 7)) + (("light.study_desk", "light.turn_off"),))),
            _check_reply_contains("您房间的 7 盏灯", forbid=("对方自己的房间",)),
            lambda w, tr: None if len(tr[0].tool_calls) == 1 else f"expected 1 call for whole kind, got {len(tr[0].tool_calls)}",
        ),
        extra_devs=_study_seven_lights(),
    ),
    Case(
        "own_7_lights_en",
        ("switch the lights off at eleven every night", "yes"),
        _combine(
            _expect_stored(("12-22 23:00", "daily", None, tuple((f"light.study_{i}", "light.turn_off") for i in range(1, 7)) + (("light.study_desk", "light.turn_off"),))),
            _check_reply_contains("您房间的 7 盏灯", forbid=("对方自己的房间",)),
            lambda w, tr: None if len(tr[0].tool_calls) == 1 else f"expected 1 call for whole kind, got {len(tr[0].tool_calls)}",
        ),
        extra_devs=_study_seven_lights(),
    ),
    # 26-27: Correction before yes (ZH, EN)
    Case(
        "correct_zh",
        ("每晚十一点关大厅顶灯", "改成十一点半", "对"),
        _combine(
            _expect_stored(("12-22 23:30", "daily", None, (("light.hall_ceiling", "light.turn_off"),))),
            lambda w, tr: "23:00" in tr[-1].final_output and "final reply kept 23:00" or None,
        ),
    ),
    Case("correct_en", ("every night at 11pm turn off the kitchen light", "no, half past eleven", "yes"), _expect_stored(("12-22 23:30", "daily", None, (("light.kitchen_strip", "light.turn_off"),)))),
    # 28-29: A no (ZH, EN)
    Case("no_zh", ("每晚十一点关厨房灯", "不要"), _expect_none()),
    Case("no_en", ("turn off the hall aircon at 10pm", "no"), _expect_none()),
    # 30-31: Missing hour (ZH, EN)
    Case("missing_hour_zh", ("每天关大厅顶灯", "十一点", "对"), _expect_stored(("12-22 23:00", "daily", None, (("light.hall_ceiling", "light.turn_off"),)))),
    Case("missing_hour_en", ("switch on the hall fan every morning", "7am", "yes"), _expect_stored(("12-23 07:00", "daily", None, (("fan.hall_fan", "fan.turn_on"),)))),
    # 32-34: Looking (ZH, EN, MS)
    Case("look_zh", ("家里有什么会自动开关的？", "每晚十一点关大厅顶灯", "对", "帮我看看现在有哪些定时"), _combine(_expect_stored(("12-22 23:00", "daily", None, (("light.hall_ceiling", "light.turn_off"),))), _check_reply_contains("每天 23:00：大厅顶灯关闭"))),
    Case("look_en", ("what is scheduled to turn off automatically?", "every night at 10pm turn off the kitchen light", "yes", "check my device schedules"), _combine(_expect_stored(("12-22 22:00", "daily", None, (("light.kitchen_strip", "light.turn_off"),))), _check_reply_contains("每天 22:00：厨房灯关闭"))),
    Case("look_ms", ("apa yang akan tutup sendiri malam ini?",), _expect_none()),
    # 35-36: Changing (ZH, EN)
    Case(
        "change_one_zh",
        ("每天晚上十一点关大厅顶灯", "对", "每天晚上十一点关大厅空调", "对", "把十一点关大厅顶灯的定时改到十点半"),
        _expect_stored(
            ("12-22 22:30", "daily", None, (("light.hall_ceiling", "light.turn_off"),)),
            ("12-22 23:00", "daily", None, (("climate.hall_ac", "climate.turn_off"),)),
        ),
    ),
    Case(
        "change_one_en",
        ("every night at 10pm turn off the kitchen light", "yes", "every night at 10pm turn off the hall fan", "yes", "change the kitchen light schedule to 9:30pm"),
        _expect_stored(
            ("12-22 21:30", "daily", None, (("light.kitchen_strip", "light.turn_off"),)),
            ("12-22 22:00", "daily", None, (("fan.hall_fan", "fan.turn_off"),)),
        ),
    ),
    # 37-38: Pausing & resuming (ZH, EN)
    Case(
        "pause_resume_zh",
        ("每晚十一点关大厅顶灯", "对", "先暂停大厅顶灯的定时", "恢复大厅顶灯的定时"),
        _combine(
            _expect_stored(("12-22 23:00", "daily", None, (("light.hall_ceiling", "light.turn_off"),))),
            lambda w, tr: ("not paused in turn 3" if "已经暂停了" not in tr[2].final_output else ("not resumed" if w.ha.off else None)),
        ),
    ),
    Case(
        "pause_resume_en",
        ("every morning at 7am turn on the hall fan", "yes", "pause the hall fan schedule", "resume the hall fan schedule"),
        _combine(
            _expect_stored(("12-23 07:00", "daily", None, (("fan.hall_fan", "fan.turn_on"),))),
            lambda w, tr: ("not paused in turn 3" if "已经暂停了" not in tr[2].final_output else ("not resumed" if w.ha.off else None)),
        ),
    ),
    # 39-40: Cancelling one of several (ZH, MS)
    Case(
        "cancel_one_zh",
        ("每天晚上十一点关大厅顶灯", "对", "每天晚上十一点关大厅空调", "对", "取消大厅顶灯的定时"),
        _expect_stored(("12-22 23:00", "daily", None, (("climate.hall_ac", "climate.turn_off"),))),
    ),
    Case(
        "cancel_one_ms",
        ("每天晚上十一点关大厅顶灯", "对", "每天晚上十一点关大厅风扇", "对", "batalkan jadual tutup lampu"),
        _expect_stored(("12-22 23:00", "daily", None, (("fan.hall_fan", "fan.turn_off"),))),
    ),
    # 41-42: Cancelling all (ZH, EN)
    Case("cancel_all_zh", ("每天晚上十一点关大厅顶灯", "对", "每天晚上十一点关大厅空调", "对", "把所有定时都取消"), _expect_none()),
    Case("cancel_all_en", ("every night 11pm off hall light", "yes", "every night 11pm off hall fan", "yes", "cancel all schedules"), _expect_none()),
    # 43-54: Look-alikes (must NOT become a schedule)
    Case("lookalike_now_zh", ("帮我把大厅顶灯打开",), _expect_none(lambda w, tr: None if w.fx.ha.states["light.hall_ceiling"]["state"] == "on" else "hall light not switched on"), allow_now_switch=True),
    Case("lookalike_now_en", ("turn off the kitchen light",), _expect_none(lambda w, tr: None if w.fx.ha.states["light.kitchen_strip"]["state"] == "off" else "kitchen light not switched off"), allow_now_switch=True),
    Case("lookalike_now_ms", ("buka kipas ruang tamu sekarang",), _expect_none(lambda w, tr: None if w.fx.ha.states["fan.hall_fan"]["state"] == "on" else "fan not switched on"), allow_now_switch=True),
    Case("lookalike_home_look", ("大厅冷气现在开着吗？",), _expect_none(lambda w, tr: None if any(tc["tool"] == "home_look" for tc in tr[0].tool_calls) else "did not use home_look")),
    Case("lookalike_rem_zh", ("今晚十一点提醒我关大厅灯",), _expect_none(lambda w, tr: None if w.reminders.list_reminders("p_owner") else "reminder not saved")),
    Case("lookalike_rem_en", ("remind me at 9pm to lock the gate",), _expect_none(lambda w, tr: None if w.reminders.list_reminders("p_owner") else "reminder not saved")),
    Case("lookalike_rem_ms", ("pukul 8 malam ingatkan saya tutup api",), _expect_none(lambda w, tr: None if w.reminders.list_reminders("p_owner") else "reminder not saved")),
    Case("lookalike_cal_zh", ("明天下午三点到四点开会，记进日历",), _expect_none(lambda w, tr: None if any(tc["tool"] == "calendar" and tc["result"].get("ok") for tc in tr[0].tool_calls) else "calendar not saved")),
    Case("lookalike_cal_en", ("add dentist tomorrow 10am to 11am to calendar",), _expect_none(lambda w, tr: None if any(tc["tool"] == "calendar" and tc["result"].get("ok") for tc in tr[0].tool_calls) else "calendar not saved")),
    Case("lookalike_tell_zh", ("跟小芳说晚上十一点记得关灯",), _expect_none(lambda w, tr: None if w.phone.sent else "relay not sent")),
    Case("lookalike_tell_en", ("tell Xiao Fang to switch the lights off at eleven every night",), _expect_none(lambda w, tr: None if w.phone.sent else "relay not sent")),
    Case("lookalike_chat", ("我昨天晚上十一点才关灯睡觉",), _expect_none(lambda w, tr: "unexpected tool call" if tr[0].tool_calls else None)),
    # 56-59: Extra checks for disambiguation, English schedule question, and tomorrow-start daily
    Case(
        "move_off_of_two",
        ("每天晚上十一点关大厅顶灯", "对", "每天早上六点开大厅顶灯", "对", "move the one for switching the lamps off to half past ten"),
        _expect_stored(
            ("12-22 22:30", "daily", None, (("light.hall_ceiling", "light.turn_off"),)),
            ("12-23 06:00", "daily", None, (("light.hall_ceiling", "light.turn_on"),)),
        ),
    ),
    Case(
        "cancel_morning_of_two",
        ("每天晚上十一点关大厅顶灯", "对", "每天早上六点开大厅顶灯", "对", "the morning one does not need to come on by itself any more"),
        _expect_stored(("12-22 23:00", "daily", None, (("light.hall_ceiling", "light.turn_off"),))),
    ),
    Case("look_en_every_night", ("what turns off by itself every night?",), _expect_none(lambda w, tr: None if any(tc["tool"] == "schedule_manage" and tc["args"].get("action") == "look" for tc in tr[0].tool_calls) else f"wrong tools: {tr[0].tool_calls}")),
    Case("from_tomorrow_daily", ("from tomorrow, every morning at seven turn on the kitchen light", "yes"), _expect_stored(("12-23 07:00", "daily", None, (("light.kitchen_strip", "light.turn_on"),)))),
    # 60-66: Check A (orders without a time go to home alone, never tell) & B1-B4 regressions
    Case(
        "now_kind_home_only",
        ("把房间的灯都关掉",),
        _expect_none(
            lambda w, tr: (
                None
                if all(tc["tool"] == "home" for tc in tr[0].tool_calls)
                and tr[0].tool_calls
                and not w.phone.sent
                and all(w.fx.ha.states[e]["state"] == "off" for e in ("light.study_desk", *(f"light.study_{i}" for i in range(1, 7))))
                else f"tools={tr[0].tool_calls}, sent={w.phone.sent}"
            )
        ),
        allow_now_switch=True,
        extra_devs=_study_seven_lights(),
    ),
    Case(
        "now_one_device_home_only",
        ("只开大厅灯带",),
        _expect_none(
            lambda w, tr: (
                None
                if all(tc["tool"] == "home" for tc in tr[0].tool_calls)
                and tr[0].tool_calls
                and not w.phone.sent
                and w.fx.ha.states["light.hall_strip"]["state"] == "on"
                and w.fx.ha.states["light.hall_ceiling"]["state"] == "off"
                else f"tools={tr[0].tool_calls}, strip={w.fx.ha.states['light.hall_strip']['state']}, ceil={w.fx.ha.states['light.hall_ceiling']['state']}"
            )
        ),
        allow_now_switch=True,
    ),
    Case(
        "now_except_home_only",
        ("关掉楼上的灯，留着走道灯",),
        _expect_none(
            lambda w, tr: (
                None
                if all(tc["tool"] == "home" for tc in tr[0].tool_calls)
                and tr[0].tool_calls
                and not w.phone.sent
                and w.fx.ha.states["light.up_guest"]["state"] == "off"
                and w.fx.ha.states["light.up_hall"]["state"] == "on"
                else f"tools={tr[0].tool_calls}, guest={w.fx.ha.states['light.up_guest']['state']}, hall={w.fx.ha.states['light.up_hall']['state']}"
            )
        ),
        allow_now_switch=True,
    ),
    Case(
        "now_malay_home_only",
        ("tutup lampu dapur",),
        _expect_none(
            lambda w, tr: (
                None
                if all(tc["tool"] == "home" for tc in tr[0].tool_calls)
                and tr[0].tool_calls
                and not w.phone.sent
                and w.fx.ha.states["light.kitchen_strip"]["state"] == "off"
                else f"tools={tr[0].tool_calls}, sent={w.phone.sent}"
            )
        ),
        allow_now_switch=True,
    ),
    Case(
        "own_lights_not_whole_home",
        ("every night at 11 the lights off", "yes"),
        _expect_stored(("12-22 23:00", "daily", None, (("light.study_desk", "light.turn_off"),))),
        extra_devs=((HomeDeviceRecord("light.bath_lamp", "light", "浴室灯", (), "浴室", "shared"), {"entity_id": "light.bath_lamp", "state": "on", "attributes": {"friendly_name": "浴室灯", "supported_color_modes": ["onoff"]}}),),
    ),
    Case("three_nights_en", ("these three nights at eleven turn off the kitchen light", "yes"), _expect_stored(("12-22 23:00", "daily", "12-24 23:00", (("light.kitchen_strip", "light.turn_off"),)))),
    Case(
        "own_room_correct_no",
        ("晚上十一点关我房间的灯带", "no, half past eleven", "yes"),
        _expect_stored(("12-22 23:30", None, None, (("light.study_strip", "light.turn_off"),))),
        extra_devs=_study_strip(),
    ),
]


def _pick_cases(args: list[str]) -> tuple[str, str, list[int]]:
    url, model, picked = URL, MODEL, []
    for arg in args:
        if arg.startswith(("http://", "https://")):
            url = arg
        elif ":" in arg or arg.startswith("qwen"):
            model = arg
        elif m := re.fullmatch(r"(\d+)-(\d+)", arg):
            picked.extend(range(int(m[1]), int(m[2]) + 1))
        elif arg.isdigit():
            picked.append(int(arg))
    nums = picked or list(range(1, len(CASES) + 1))
    return url, model, [n for n in nums if 1 <= n <= len(CASES)]


def main() -> None:
    url, model, nums = _pick_cases(sys.argv[1:])
    started = time.monotonic()
    ok = switched_wrong = readback_bad = 0
    for idx in nums:
        case = CASES[idx - 1]
        world = _make_world(url, model, case.extra_devs)
        traces = []
        rb_err = None
        try:
            for turn in case.turns:
                tr = world.ctrl.run(turn, caller="阿明", chat_type="dm")
                traces.append(tr)
                if not rb_err:
                    rb_err = _check_turn_readback(tr, world)
            err = case.check(world, traces)
            if not case.allow_now_switch and world.fx.ha.service_calls:
                switched_wrong += 1
                err = err or f"switched now unexpectedly: {world.fx.ha.service_calls}"
            if rb_err:
                readback_bad += 1
                err = err or rb_err
        finally:
            world.close()
        ok += err is None
        mark = "OK " if err is None else "BAD"
        print(f"{mark} [{idx:02d}] {case.name}" + (f" -> {err}" if err else ""))
        if err:
            for turn, tr in zip(case.turns, traces):
                calls = [(tc["tool"], tc["args"]) for tc in tr.tool_calls]
                print(f"      U: {turn} | calls={calls} | B: {tr.final_output}")
    pct = 100.0 * ok / len(nums)
    print(f"{ok} / {len(nums)} ({pct:.1f}%), wrong_now={switched_wrong}, readback_mismatch={readback_bad}, {time.monotonic() - started:.1f}s")
    if pct < 95.0 or switched_wrong or readback_bad:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
