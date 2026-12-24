"""How often the real model reads right when a device is to be switched. Needs Ollama; not part of the automatic tests.

python -m exams.schedules [base_url] [model]
"""

from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from butler.agent_core import CONTEXT_TOKENS, LocalModel
from butler.time_reader import TimeReader, say_schedule

NOW = datetime(2026, 12, 22, 14, 10)  # a Tuesday
WORKDAYS, WEEKEND = [0, 1, 2, 3, 4], [5, 6]

# what was said | first time | repeat: freq, or the days of the week | last time
CASES = [
    ("每晚11点关掉客厅的灯", "12-22 23:00", "daily", None),
    ("每天早上六点半开厨房的灯", "12-23 06:30", "daily", None),
    ("半小时后关冷气", "12-22 14:40", None, None),
    ("再过一个半钟帮我关风扇", "12-22 15:40", None, None),
    ("今晚十一点关灯", "12-22 23:00", None, None),
    ("明早七点开窗帘", "12-23 07:00", None, None),
    ("这三晚十一点关灯", "12-22 23:00", "daily", "12-24 23:00"),
    ("接下来两个晚上十点关冷气", "12-22 22:00", "daily", "12-23 22:00"),
    ("到星期天为止每晚十一点关灯", "12-22 23:00", "daily", "12-27 23:00"),
    ("每天下午五点开客厅冷气，做到月底31号", "12-22 17:00", "daily", "12-31 17:00"),
    ("工作日早上七点开我房间的灯", "12-23 07:00", WORKDAYS, None),
    ("周末早上九点开客厅的窗帘", "12-26 09:00", WEEKEND, None),
    ("星期一到星期五晚上十点关灯", "12-22 22:00", WORKDAYS, None),
    ("每个星期三晚上八点开客厅冷气", "12-23 20:00", [2], None),
    ("每星期一和星期四早上八点开风扇", "12-24 08:00", [0, 3], None),
    ("turn off the living room lights every night at 11pm", "12-22 23:00", "daily", None),
    ("turn off my aircon in 45 minutes", "12-22 14:55", None, None),
    ("switch on the fan at 6am every weekday", "12-23 06:00", WORKDAYS, None),
    ("tutup lampu ruang tamu setiap malam pukul 11", "12-22 23:00", "daily", None),
    ("dua jam lagi tutup aircond", "12-22 16:10", None, None),
    ("buka kipas esok pukul 7 pagi", "12-23 07:00", None, None),
    ("每晚十二点关全家的灯", "12-23 00:00", "daily", None),
    ("星期五晚上十二点关灯", "12-26 00:00", None, None),
    ("每天早上十点开风扇，到下个星期三为止", "12-23 10:00", "daily", "12-30 10:00"),
    ("kipas on every day 3pm sampai hari Ahad", "12-22 15:00", "daily", "12-27 15:00"),
    ("冷气开到早上六点就关", "12-23 06:00", None, None),
    ("十一点关灯", "12-22 23:00", None, None),
    ("每天关灯", None, None, None),
    ("等下关灯", None, None, None),
    ("每两天早上八点开抽风机", "12-23 08:00", "daily", None),
    ("后天下午三点关客厅的冷气", "12-24 15:00", None, None),
    ("只做两次，每晚十一点关灯", "12-22 23:00", "daily", "12-23 23:00"),
]


def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:11434"
    name = sys.argv[2] if len(sys.argv) > 2 else "qwen3.5:4b"
    reader = TimeReader(LocalModel(model=name, base_url=url, num_ctx=CONTEXT_TOKENS, keep_alive=-1).fill)

    def ask(case: tuple) -> str:
        said, first, repeat, last = case
        got = reader.read_schedule(said, NOW)
        have = (None, None, None)
        if got:
            every = got.repeat and (got.repeat.get("days") or (got.repeat["freq"] if got.repeat["freq"] != "weekly" else [got.first.weekday()]))
            have = (f"{got.first:%m-%d %H:%M}", every, f"{got.last:%m-%d %H:%M}" if got.last else None)
        mark = "OK " if have == (first, repeat, last) else "BAD"
        return f"{mark} {said} | {say_schedule(got, NOW) if got else '没说几点'}" + ("" if mark == "OK " else f" | {have}")

    with ThreadPoolExecutor(1) as pool:
        lines = list(pool.map(ask, CASES))
    print("\n".join(lines))
    print(f"{sum(line.startswith('OK') for line in lines)} / {len(lines)}")


if __name__ == "__main__":
    main()
