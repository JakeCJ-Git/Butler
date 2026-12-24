"""The mould drying of an air conditioner: a switch of its own that no other order touches."""

from __future__ import annotations

import tempfile
import unittest

from butler.agent_home import home_tool, plan_home

from .test_agent_home import _HomeFixture

_SWITCH = "switch.north_ac_mold_proof"


class TestMould(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.fx = _HomeFixture(tmp.name)
        self.addCleanup(self.fx.close)
        self.fx.backend.caller = "小芳"

    def add_switch(self) -> None:
        with self.fx.ha.lock:
            self.fx.ha.states[_SWITCH] = {"entity_id": _SWITCH, "state": "on", "attributes": {}}

    def state(self, entity_id: str) -> str:
        return self.fx.ha.snapshot_states()[entity_id]["state"]

    def test_the_form_is_unchanged_without_the_switch(self) -> None:
        before = home_tool(self.fx.backend)
        self.assertNotIn("防霉", str(before))
        self.add_switch()
        after = home_tool(self.fx.backend)
        self.assertIn("part", after["input_schema"]["properties"])
        del after["input_schema"]["properties"]["part"]
        self.assertEqual(str(after), str(before))

    def test_off_and_on_again_leave_the_unit_alone(self) -> None:
        self.add_switch()
        result = self.fx.run(action="off", device="冷气", part="防霉")
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.state(_SWITCH), self.state("climate.north_ac")), ("off", "cool"))
        self.assertIn("马上停", result["note"])
        self.assertFalse(self.fx.run(action="off", device="冷气", part="防霉")["changed"])
        self.assertTrue(self.fx.run(action="on", device="冷气", part="防霉")["ok"])
        self.assertEqual(self.state(_SWITCH), "on")

    def test_other_orders_never_touch_it(self) -> None:
        self.add_switch()
        self.fx.run(action="off", device="冷气")
        self.fx.run(action="off", device="全部", room="全家")
        self.assertEqual((self.state(_SWITCH), self.state("climate.north_ac")), ("on", "off"))

    def test_a_unit_without_it_is_told_and_nothing_is_switched(self) -> None:
        result = self.fx.run(action="off", device="冷气", part="防霉")
        self.assertFalse(result["ok"])
        self.assertIn("没有防霉功能", result["error"])
        self.assertEqual(self.state("climate.north_ac"), "cool")

    def test_whoever_may_not_use_the_unit_may_not_use_its_switch(self) -> None:
        self.add_switch()
        self.fx.backend.caller = "路人"
        result = self.fx.backend.execute("home_control", {"targets": [{"entity_id": _SWITCH, "service": "switch.turn_off"}]})
        self.assertFalse(result["ok"])
        self.assertEqual(self.state(_SWITCH), "on")

    def test_it_is_not_stored_as_a_timer(self) -> None:
        self.add_switch()
        self.assertFalse(plan_home(self.fx.backend, {"action": "off", "device": "冷气", "part": "防霉"})["ok"])


if __name__ == "__main__":
    unittest.main()
