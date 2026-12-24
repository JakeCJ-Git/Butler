"""What a lamp and an air conditioner can do besides on, off and degrees: which white, which scene, which special function."""

from __future__ import annotations

import tempfile
import unittest
from typing import Any

from butler.agent_home import device_order, home_tool, plan_home, run_home
from butler.agent_tools import ButlerTools
from butler.home_devices import HomeDeviceRecord

from .test_agent_home import _HomeFixture

_SCENES = ["空场景（灯不在任何情况模式时，上报该属性值）", "阅读模式", "月光（夜间）模式"]


class LampTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.fx = _HomeFixture(tmp.name)
        self.addCleanup(self.fx.close)
        for eid, name, state in (("light.desk", "书桌灯", "on"), ("light.shelf", "书架灯", "off")):
            on = state == "on"
            self.fx.store.upsert_device(HomeDeviceRecord(eid, "light", name, (), "画室", "shared"))
            self.fx.ha.states[eid] = {
                "entity_id": eid,
                "state": state,
                "attributes": {
                    "friendly_name": name, "supported_color_modes": ["color_temp"], "min_color_temp_kelvin": 2700, "max_color_temp_kelvin": 6500, "effect_list": _SCENES,
                    "brightness": 153 if on else None, "color_temp_kelvin": 4000 if on else None, "effect": _SCENES[0] if on else None,
                },
            }
        self.fx.store.upsert_device(HomeDeviceRecord("climate.studio", "climate", "冷气", (), "画室", "shared"))
        self.fx.ha.states["climate.studio"] = {
            "entity_id": "climate.studio",
            "state": "cool",
            "attributes": {"friendly_name": "冷气", "hvac_modes": ["off", "cool"], "preset_modes": ["none", "boost", "eco"], "preset_mode": "none", "min_temp": 16, "max_temp": 30, "temperature": 25},
        }

    def order(self, said: str, *answers: dict[str, Any], later: bool = False, **args: Any) -> dict[str, Any]:
        """The order after the lamp's own questions, answered in turn; what was asked is kept in `asked`."""
        self.asked: list[tuple[str, dict[str, Any]]] = []
        left = list(answers)

        def fill(messages: Any, form: Any) -> dict[str, Any]:
            self.asked.append((messages[0]["content"], form["properties"]))
            return left.pop(0)

        out = device_order(self.fx.backend, fill, said, {"room": "画室", **args}, later)
        self.assertFalse(left, "fewer questions than expected")
        return out

    def lamp(self, eid: str = "light.desk") -> dict[str, Any]:
        state = self.fx.ha.snapshot_states()[eid]
        return {"state": state["state"], **state["attributes"]}

    def test_a_bit_is_one_step_and_only_for_the_lamps_that_are_on(self) -> None:
        order = self.order("灯调亮一点", {"want": "A"}, device="灯", action="up")
        self.assertEqual((order["action"], order["setting"], order["number"]), ("up", "brightness", 10))
        done = run_home(self.fx.backend, order)
        self.assertTrue(done["ok"], done)
        self.assertIn("从60%调到70%", str(done["done"]))
        self.assertEqual(self.lamp("light.shelf")["state"], "off")

        done = run_home(self.fx.backend, self.order("灯调暖一点", {"want": "D"}, device="灯", action="up"))
        self.assertIn("从4000K调到3500K，光更暖了", str(done["done"]))
        self.assertEqual(self.lamp()["color_temp_kelvin"], 3500)

    def test_a_step_stops_at_the_end_and_never_switches_off(self) -> None:
        self.fx.ha.states["light.desk"]["attributes"].update(brightness=13, color_temp_kelvin=2900)
        run_home(self.fx.backend, {"room": "画室", "device": "书桌灯", "action": "down", "setting": "brightness", "number": 10})
        self.assertEqual((self.lamp()["state"], self.lamp()["brightness"]), ("on", 3))
        run_home(self.fx.backend, {"room": "画室", "device": "书桌灯", "action": "down", "setting": "color_temp", "number": 500})
        self.assertEqual(self.lamp()["color_temp_kelvin"], 2700)

    def test_what_was_said_in_numbers_is_not_asked_again(self) -> None:
        for said, args in (
            ("书桌灯调到30%", {"action": "set", "setting": "brightness", "number": 30}),
            ("书桌灯调暗百分之三十", {"action": "down", "setting": "brightness", "number": 30}),
            ("开书桌灯", {"action": "on"}),
            ("关书桌灯", {"action": "off"}),
        ):
            with self.subTest(said):
                self.assertEqual(self.order(said, device="书桌灯", **args), {"room": "画室", "device": "书桌灯", **args})
        self.assertEqual(self.order("冷气调低", device="冷气", action="down")["device"], "冷气")  # no lamp

    def test_the_menu_has_what_these_lamps_can_do(self) -> None:
        order = self.order("书桌灯开阅读模式", {"want": "G"}, {"want": "A"}, device="书桌灯", action="on", mode="阅读")
        self.assertIn("G 灯自带的模式：阅读模式、月光（夜间）模式", self.asked[0][0])
        self.assertTrue(self.asked[1][0].endswith("A 阅读模式\nB 月光（夜间）模式\nC 没有说是哪一个，或者只是问有哪些"))  # being in no scene is a report, not a wish
        done = run_home(self.fx.backend, order)
        self.assertIn("已换成阅读模式", str(done["done"]))
        self.assertEqual(self.lamp()["effect"], "阅读模式")

        self.order("书桌灯暖一点", {"want": "A"}, device="书桌灯", action="up", setting="color_temp")
        self.assertNotIn("亮度", self.asked[0][0])
        self.order("厨房灯", device="厨房灯", room="厨房", action="set")  # on and off is all it can: nothing to choose
        self.assertEqual(self.asked, [])

    def test_a_question_changes_nothing(self) -> None:
        for answers in ([{"want": "H"}], [{"want": "G"}, {"want": "C"}]):
            self.assertEqual("look", self.order("书桌灯换个模式", *answers, device="书桌灯", action="set")["action"])
        order = self.order("书桌灯有什么模式可以选", {"want": "H"}, device="书桌灯", action="set")
        self.assertIn("阅读模式", run_home(self.fx.backend, order)["devices"][0]["can_be_set_to"])
        cooler = run_home(self.fx.backend, {"room": "画室", "device": "冷气", "action": "set"})
        self.assertIn("模式：制冷、强力、省电", cooler["devices"][0]["can_be_set_to"])
        self.assertIn("没有动", cooler["note"])
        self.assertEqual(self.fx.ha.service_calls, [])

    def test_a_look_tells_what_can_be_chosen(self) -> None:
        self.fx.ha.states["light.desk"]["attributes"]["effect"] = "阅读模式"
        seen = run_home(self.fx.backend, {"room": "画室", "device": "书桌灯", "action": "look"})["devices"][0]
        self.assertIn("亮度60%，色温4000K，自然光，模式：阅读模式", seen["state"])
        self.assertIn("2700K 到 6500K；模式：阅读模式、月光（夜间）模式", seen["can_be_set_to"])
        self.fx.ha.states["light.desk"]["attributes"]["effect"] = _SCENES[0]
        self.assertNotIn("空场景", str(run_home(self.fx.backend, {"room": "画室", "device": "书桌灯", "action": "look"})))

    def test_the_special_functions_of_an_air_conditioner(self) -> None:
        on = {"room": "画室", "device": "冷气", "action": "set", "mode": "强力"}
        self.assertIn("强力已打开", str(run_home(self.fx.backend, on)["done"]))
        self.assertEqual((self.lamp("climate.studio")["preset_mode"], self.lamp("climate.studio")["temperature"]), ("boost", 25))
        self.assertIn("强力开着", str(run_home(self.fx.backend, {**on, "action": "look"})))

        off = self.order("强力关掉", {"want": "B"}, {"want": "B"}, device="冷气", action="off")
        self.assertIn("强力已关掉，冷气照常开着", str(run_home(self.fx.backend, off)["done"]))
        self.assertEqual((self.lamp("climate.studio")["preset_mode"], self.lamp("climate.studio")["state"]), ("none", "cool"))

        self.assertNotIn("强力", str(home_tool(self.fx.backend)))  # seen with every lamp order, it led those astray
        self.assertEqual("off", self.order("关冷气", {"want": "A"}, device="冷气", action="off")["action"])

        missing = run_home(self.fx.backend, {**on, "mode": "睡眠"})
        self.assertIn("只有：制冷、强力、省电", str(missing))

        run_home(self.fx.backend, {"room": "画室", "device": "冷气", "action": "off"})
        self.assertTrue(run_home(self.fx.backend, on)["ok"])
        self.assertEqual((self.lamp("climate.studio")["preset_mode"], self.lamp("climate.studio")["state"]), ("boost", "cool"))

    def test_home_assistant_is_not_asked_for_what_a_device_has_not(self) -> None:
        for target in (
            {"entity_id": "light.desk", "service": "light.turn_on", "data": {"effect": "派对"}},
            {"entity_id": "climate.studio", "service": "climate.set_preset_mode", "data": {"preset_mode": "sleep"}},
        ):
            self.fx.ha.clear_calls()
            self.assertFalse(self.fx.backend.execute("home_control", {"targets": [target]})["ok"])
            self.assertEqual(self.fx.ha.service_calls, [])

    def test_for_later_nothing_is_told_as_done_or_compared_with_now(self) -> None:
        order = self.order("晚上十一点书桌灯换成暖光", {"want": "B"}, {"number": 2700}, later=True, device="书桌灯", action="set")
        self.assertNotIn("比现在", self.asked[0][0])
        planned = plan_home(self.fx.backend, order)
        self.assertEqual({"color_temp_kelvin": 2700}, planned["targets"][0]["data"])
        self.assertIn("调到色温2700K，暖光", planned["what"])
        dimmed = plan_home(self.fx.backend, {"room": "画室", "device": "书桌灯", "action": "set", "setting": "brightness", "number": 30})["what"]
        self.assertTrue(dimmed.endswith("亮度调到30%"), dimmed)
        asked = self.order("晚上十一点书桌灯调暗一点", {"want": "D"}, later=True, device="书桌灯", action="set")
        self.assertIn("missing", plan_home(self.fx.backend, asked))
        self.assertEqual([], self.fx.ha.service_calls)

    def test_a_question_is_not_told_as_an_order_carried_out(self) -> None:
        self.fx.backend.current_goal = "书桌灯有什么模式可以选"
        fill = lambda messages, form: {"want": "H"} if "want" in form["properties"] else {}
        result = ButlerTools(self.fx.backend, lambda: None, fill=fill)._home({"room": "画室", "device": "书桌灯", "action": "set"}, {})
        self.assertEqual({"room": "画室", "device": "书桌灯", "action": "look"}, result["carried_out"])
        self.assertIn("阅读模式", result["devices"][0]["can_be_set_to"])
        self.assertEqual([], self.fx.ha.service_calls)

    def test_a_number_nobody_said_is_not_told_as_set(self) -> None:
        self.fx.backend.current_goal = "冷气开强力"
        answers = [{"want": "B"}, {"want": "A"}]
        fill = lambda messages, form: answers.pop(0) if "want" in form["properties"] else {}
        wrote = {"room": "画室", "device": "冷气", "action": "set", "setting": "temperature", "number": 16, "mode": "制冷", "wind": 3}
        result = ButlerTools(self.fx.backend, lambda: None, fill=fill)._home(wrote, {})
        self.assertEqual({"room": "画室", "device": "冷气", "part": "强力", "action": "on"}, result["carried_out"])
        self.assertEqual((self.lamp("climate.studio")["preset_mode"], self.lamp("climate.studio")["temperature"]), ("boost", 25))


if __name__ == "__main__":
    unittest.main()
