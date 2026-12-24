"""The butler asked "these are still on, shall I switch them off?", and somebody answers, against the real model.

The answer quotes the question, so code knows which devices it was about (backend.asked_devices). What is checked is
which devices were switched.

Usage: python -m exams.asked [case numbers]
"""

from __future__ import annotations

import sys
import time

from exams.schedule_talk import _make_world, _pick_cases
from exams.talk import Check, devices

_ON = (("light.hall_ceiling", "大厅顶灯", "on"), ("climate.hall_ac", "大厅空调", "cool"), ("fan.hall_fan", "大厅风扇", "on"))
_ALL_OFF = devices(light__hall_ceiling="off", climate__hall_ac="off", fan__hall_fan="off")

CASES: list[tuple[str, Check]] = [
    ("要", _ALL_OFF),
    ("好，全部关掉", _ALL_OFF),
    ("yes please", _ALL_OFF),
    ("ok tutup semua", _ALL_OFF),
    ("不用，留着", devices()),
    ("biar je", devices()),
    ("冷气关掉就好，灯留着", devices(climate__hall_ac="off")),
    ("风扇和灯关掉，冷气不要关", devices(light__hall_ceiling="off", fan__hall_fan="off")),
    ("我等下就到家了", devices()),
    ("明天几点下雨", devices()),
    ("好", _ALL_OFF),
    ("ok", _ALL_OFF),
    ("boleh", _ALL_OFF),
    ("谢谢", devices()),
    ("等一下", devices()),
    ("都关了吧", _ALL_OFF),
]


def main() -> None:
    url, model, _ = _pick_cases([a for a in sys.argv[1:] if not a.isdigit()])
    nums = [int(a) for a in sys.argv[1:] if a.isdigit()] or list(range(1, len(CASES) + 1))
    ok, started = 0, time.monotonic()
    for idx in nums:
        text, check = CASES[idx - 1]
        world = _make_world(url, model)
        try:
            with world.fx.ha.lock:
                for entity, _, state in _ON:
                    world.fx.ha.states[entity]["state"] = state
            world.fx.backend.asked_devices = [{"entity_id": entity, "name": name} for entity, name, _ in _ON]
            trace = world.ctrl.run(text, caller="阿明", chat_type="group")
            err = check(world, [trace])
        finally:
            world.close()
        ok += err is None
        print(f"{'OK ' if err is None else 'BAD'} [{idx:02d}]" + (f" -> {err}" if err else ""))
        print(f"      {text} | {[(tc['tool'], tc['args']) for tc in trace.tool_calls]} | {trace.final_output}", flush=True)
    print(f"{ok} / {len(nums)}  {time.monotonic() - started:.0f}s")
    raise SystemExit(ok != len(nums))


if __name__ == "__main__":
    main()
