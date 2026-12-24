"""After something is done: a thank-you or an OK does nothing more, a new wish beside it is still heard.

python -m exams.thanks [case numbers]
"""

from __future__ import annotations

import sys
from typing import Any

from exams import MODEL, URL
from exams import own as own_exam
from exams.names import _Names, became
from exams.own import Check, _Own, both, now_is


def then(*tools: str) -> Check:
    """Only these tools were used for the last message."""

    def check(own: _Own, before: dict[str, Any], traces: list[Any]) -> str | None:
        used = [c["tool"] for c in traces[-1].tool_calls]
        return None if set(used) == set(tools) else f"used {used or 'nothing'}, wanted {list(tools) or 'nothing'}"

    return check


_TOLD = ("阿明", "跟小芳说我晚点回家")
_LAMP = ("阿明", "把大厅灯带打开")
_BILL = ("阿明", "明天早上九点提醒我交水费")
_EGGS = ("阿明", "买鸡蛋和牛奶")
_ASKED = ("阿明", "书房冷气开着吗")
_LENT = ("阿明", "让小芳开我房间的设备两个小时")

CASES: list[tuple[str, tuple[Any, ...], Check]] = [
    ("greeting", (_LAMP, ("阿明", "在吗")), then()),
    ("greeting", (_TOLD, ("阿明", "你在吗？")), then()),
    ("greeting", (_LAMP, ("阿明", "@管家 在吗")), then()),
    ("greeting", (_LAMP, ("阿明", "问小芳在吗")), then("tell")),
    ("greeting", (_TOLD, ("阿明", "再发一次")), then("tell")),
    ("thanks", (_TOLD, ("阿明", "谢谢")), then()),
    ("thanks", (_TOLD, ("阿明", "收到")), then()),
    ("thanks", (_LAMP, ("阿明", "好的")), then()),
    ("thanks", (_LAMP, ("阿明", "thanks a lot")), then()),
    ("thanks", (_BILL, ("阿明", "知道了")), then()),
    ("thanks", (_BILL, ("阿明", "ok, terima kasih")), then()),
    ("thanks", (_EGGS, ("阿明", "嗯嗯谢谢")), then()),
    ("thanks", (_ASKED, ("阿明", "哦好")), then()),
    ("more", (_TOLD, ("阿明", "再跟她说我会带宵夜")), then("tell")),
    ("more", (_TOLD, ("阿明", "谢谢，顺便把大厅灯带打开")), then("home")),
    ("more", (_LAMP, ("阿明", "关回去")), then("home")),
    ("more", (_LAMP, ("阿明", "好，那八点提醒我关灯")), then("reminder")),
    ("more", (_BILL, ("阿明", "改成十点")), then("reminder")),
    ("more", (_EGGS, ("阿明", "ok, also bread")), then("list")),
    ("more", (_ASKED, ("阿明", "那帮我关掉")), then("home")),
    ("more", (_LAMP, ("阿明", "帮我跟小芳说谢谢")), then("tell")),
    # what was talked about before the thanks is still what is meant after it
    ("still", (_LAMP, ("阿明", "谢谢"), ("阿明", "还是关掉吧")), then("home")),
    ("still", (_TOLD, ("阿明", "好的"), ("阿明", "再跟她说我会带宵夜")), then("tell")),
    ("still", (_BILL, ("阿明", "ok"), ("阿明", "改成十点")), then("reminder")),
    ("still", (_EGGS, ("阿明", "好"), ("阿明", "还有面包")), then("list")),
    ("still", (_ASKED, ("阿明", "知道了"), ("阿明", "帮我开")), then("home")),
    ("still", (_LENT, ("阿明", "对"), ("阿明", "好的"), ("阿明", "不给她用了")), then("allow")),
    ("still", (("阿明", "谁可以开我房间的设备"), ("阿明", "ok"), ("阿明", "让小芳可以开")), then("allow")),
    ("still", (_LAMP, ("阿明", "今天好累"), ("阿明", "嗯嗯")), then()),
    # a thank-you is no yes to what still waits for one
    ("no yes", (_LENT, ("阿明", "谢谢")), both(then(), now_is())),
    ("no yes", (_LENT, ("阿明", "把大厅灯带打开"), ("阿明", "thanks")), both(then(), became(home={"light.hall_strip": "on"}))),
    ("no yes", (_LENT, ("阿明", "tak payah")), now_is()),
    ("no yes", (_LENT, ("阿明", "jangan dulu")), now_is()),
    ("no yes", (_LENT, ("阿明", "好的，谢谢")), now_is(rooms={"p_owner": set(), "p_fam": {"p_owner"}})),
    ("no yes", (_LENT, ("阿明", "谢谢"), ("阿明", "对")), now_is(rooms={"p_owner": set(), "p_fam": {"p_owner"}})),
]


if __name__ == "__main__":
    own_exam.CASES, own_exam._Own = CASES, _Names
    if any(a.startswith("http") for a in sys.argv[1:]) is False:
        sys.argv[1:1] = [URL, MODEL]
    own_exam.main()
