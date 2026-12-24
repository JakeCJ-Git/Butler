"""What the notices say: a heading, the facts in order of time or urgency, and a word of the old butler: calm, few words, caring.

The facts come from code and are never phrased by the model, so nothing can be invented. *…* is bold in WhatsApp
(https://faq.whatsapp.com/539178204879377).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, NamedTuple

_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_KIND_ICONS = {"light": "💡", "climate": "❄️", "fan": "🌀"}

# One a day from its group, so that the same words do not come back every morning.
_FREE_DAY = (
    "今天没有安排。人闲下来，心也该闲一闲 🌿",
    "今天整天是您自己的，慢慢过 🍵",
    "无事便是好日子，不必急着把它填满 ☕",
)
_FREE_WEEKEND = (
    "周末没有安排，多睡一会儿，不算偷懒 😴",
    "难得清闲，和家里人坐下来吃顿饭吧 🍜",
    "周末无事，出去走走，透透气 🌳",
)
_EASY_DAY = (
    "事情不多，慢慢来，反而快 🍵",
    "今天步子刚好，不必赶 🌿",
    "该记的都在上面了，您安心出门 🚪",
)
_BUSY_DAY = (
    "今天事多，一件一件来，急也急不来 🍵",
    "再忙也要吃饭喝水，这个省不得 🥣",
    "今天的事都列在上面，照着走，不会乱 📋",
)
_BUSY_FROM = 3


class Plan(NamedTuple):
    """Something of the day, an appointment or a reminder."""

    start: datetime
    title: str
    end: datetime | None = None
    all_day: bool = False
    family: bool = False
    reminder: bool = False


def day_zh(day: date) -> str:
    return f"{day.month}月{day.day}日 {_WEEKDAYS[day.weekday()]}"


def _number(value: float) -> str:
    return f"{round(value, 1):g}"


def weather_lines(facts: dict[str, Any]) -> str:
    """`facts` as WeatherService.today_facts gives them."""
    low, high, rain = facts.get("low"), facts.get("high"), facts.get("rain_mm")
    degrees = "" if low is None or high is None else f"{low:.0f}°C" if round(low) == round(high) else f"{low:.0f}–{high:.0f}°C"
    sky = facts.get("sky") or ""
    if rain:
        since = f"，大约 {facts['rain_from']:%H:%M} 开始" if facts.get("rain_from") else ""
        return f"🌧️ *{'，'.join(p for p in (degrees, '今天会下雨') if p)}*\n约 {_number(rain)} 毫米{since}，带伞再出门 ☂️"
    return f"🌤️ *{'，'.join(p for p in (degrees, sky) if p)}*" + ("\n看来不会下雨" if rain == 0 else "")


def _plan_line(plan: Plan) -> str:
    if plan.reminder:
        when = f"⏰ {plan.start:%H:%M}"
    elif plan.all_day:
        when = "📌 全天"
    else:
        when = f"📍 {plan.start:%H:%M}" + (f"–{plan.end:%H:%M}" if plan.end is not None else "")
    return f"{when}  {plan.title}{'（全家）' if plan.family else ''}"


def day_sections(weather: dict[str, Any] | None, plans: Sequence[Plan], todos: Sequence[str] = ()) -> list[str]:
    out = [weather_lines(weather)] if weather else []
    if plans:
        in_order = sorted(plans, key=lambda p: (not p.all_day, p.start, p.title))
        out.append("🗓️ *今天的安排*\n" + "\n".join(_plan_line(p) for p in in_order))
    if todos:
        out.append("📝 *还没做的事*\n" + "\n".join(f"{n}. {text}" for n, text in enumerate(todos, 1)))
    return out


def morning(name: str, day: date, sections: Sequence[str], unread: Sequence[str] = ()) -> str:
    missing = [f"⚠️ 智能家居暂时连不上，{'、'.join(unread)}还没读到，读到了我再补给您。"] if unread else []
    return "\n\n".join([f"☀️ *{name}，早*\n今天是 {day_zh(day)}", *sections, *missing])


def morning_followup(name: str, sections: Sequence[str]) -> str:
    return "\n\n".join([f"☀️ *{name}，早上没读到的，现在补上*", *sections])


def closing(day: date, plans: int) -> str:
    """The last line of the morning report."""
    if plans >= _BUSY_FROM:
        group = _BUSY_DAY
    elif plans:
        group = _EASY_DAY
    else:
        group = _FREE_WEEKEND if day.weekday() >= 5 else _FREE_DAY
    return group[day.toordinal() % len(group)]


_BIRTHDAY_NEXT = {
    14: "日子还早，送什么，慢慢想 🎁",
    7: "要订蛋糕、订位子，这几天正合适 🍰",
    3: "礼物和蛋糕，该备好了 🎁",
    2: "还没准备的，今天还来得及 🎁",
    1: "明天见了面，记得说一声生日快乐。心意到了，比礼贵重 🎂",
}


def birthday(title: str, day: date, days_left: int) -> str:
    when = {1: "明天", 2: "后天"}.get(days_left, f"再过 {days_left} 天")
    return f"🎂 *{when}是{title}的生日*\n📅 {day_zh(day)}\n{_BIRTHDAY_NEXT[days_left]}\n\n{title}那边，我没有提 🤫"


def paper_expires(label: str, day: date, days_left: int) -> str:
    when = "今天到期" if days_left == 0 else f"还有 {days_left} 天到期"
    return f"🪪 *{label}：{when}*\n{day.year}年{day_zh(day)}。{'今天就去办吧，别拖过去' if days_left == 0 else '早些去办，省得到时候赶'} 📄"


def paper_wanted(who: str, label: str) -> str:
    return f"🔐 *{who}想要您的私人文件*\n📄 {label}\n\n给不给，您说了算。一天内没回，我就先不给"


def paper_refused(owner: str, label: str) -> str:
    return f"🔐 「{label}」{owner}这次不方便给。真要用，您直接跟{owner}说一声"


def paper_unanswered(owner: str, label: str) -> str:
    return f"🔐 {owner}一天没有回话，「{label}」这次先不发。还要用，再跟我说"


def appliance_done(name: str, number: int, last: int, minutes: int, reactions: bool = False) -> str:
    """The `number`-th word about it, `minutes` after the end."""
    if number == 1:
        return f"🧺 *{name}好了*\n衣服可以拿出来了，别放太久 👕"
    # Asked, not claimed: only somebody who stayed in the room or touched the machine was noticed.
    if number < last:
        how = "给这条点个赞，或引用它回我一声" if reactions else "引用这条回我一声"
        return f"🧺 *{name}里的衣服，拿了吗？*\n好了 {minutes} 分钟了。还在里面的话，谁得空，顺手拿一下 👕\n已经拿了，就{how}，我不再念叨"
    return f"🧺 *{name}里的衣服，拿了吗？*\n好了 {minutes} 分钟了。还在里面的话，再放可要皱了。我只再提这一次 👕"


def low_battery(name: str, percent: str) -> str:
    return f"🔋 *{name}快没电了*\n只剩 {percent}%。得空换上电池，别等它停了才想起来"


def _by_kind(devices: Sequence[dict[str, str]]) -> str:
    """`devices`: name and kind."""
    by_kind: dict[str, list[str]] = {}
    for device in devices:
        by_kind.setdefault(_KIND_ICONS.get(device.get("kind", ""), "🔌"), []).append(device["name"])
    order = [*_KIND_ICONS.values(), "🔌"]
    return "\n".join(f"{icon} {'、'.join(sorted(by_kind[icon]))}" for icon in order if icon in by_kind)


def left_on(devices: Sequence[dict[str, str]], km: float) -> str:
    """`devices`: name and kind."""
    lines = _by_kind(devices)
    return f"🏠 *大家都离家超过 {km:g} 公里了，家里还开着：*\n{lines}\n\n要我关掉吗？引用这条，回我一声就行"


def empty_room(room: str, devices: Sequence[dict[str, str]], minutes: int) -> str:
    return (
        f"🚪 *{room}没有人，还开着：*\n{_by_kind(devices)}\n感应器超过 {minutes} 分钟没看到人了。得空看一眼，该关就关\n\n"
        "嫌我多话，就说「关掉房间没人的提醒」"
    )


def drum_clean(count: str) -> str:
    return f"🫧 *洗衣机的滚筒，该洗一洗了*\n机器的计数到 {count} 次了。\n\n得空跑一次滚筒清洁。洗衣服的东西，自己也得干净"


def lint_filter(runs: int = 0) -> str:
    since = f"又烘了 {runs} 次了。" if runs else ""
    return f"🧹 *烘干机的滤网，该清了*\n{since}把棉絮清掉，衣服干得快，也安全些"


def tomorrow(day: date, plans: Sequence[Plan]) -> str:
    in_order = sorted(plans, key=lambda p: (not p.all_day, p.start, p.title))
    lines = "\n".join(_plan_line(p) for p in in_order)
    return f"🌙 *明天的安排*\n{day_zh(day)}\n{lines}\n\n早点歇着，明天的事，明天再操心 🍵"


def event_soon(plan: Plan) -> str:
    family = "（全家）" if plan.family else ""
    return f"📍 *{plan.title}{family}：快开始了*\n{day_zh(plan.start.date())} {plan.start:%H:%M}\n\n可以准备了，不必赶 🍵"


def shopping_leave(items: Sequence[str]) -> str:
    lines = "\n".join(f"{n}. {text}" for n, text in enumerate(items, 1))
    return f"🛒 *出门了？清单上还有几样要买*\n{lines}\n\n顺路就带回来，不顺路，改天也行"


def shopping_month(items: Sequence[str], *, middle: bool) -> str:
    head = f"🛒 *{'月中' if middle else '月底'}了，该添置东西了吗？*"
    if not items:
        return f"{head}\n清单是空的。家里缺什么，跟我说一声，我记着 📝"
    lines = "\n".join(f"{n}. {text}" for n, text in enumerate(items, 1))
    return f"{head}\n{lines}\n\n还缺什么，跟我说，我加上去 📝"


def home_assistant_down(why: str) -> str:
    return f"⚠️ *智能家居断线了*\n{why}。\n灯和冷气，先用墙上的开关和遥控器。不必慌，恢复了我会说一声"


def home_assistant_back() -> str:
    return "✅ *智能家居恢复了*\n开灯、开冷气，照常吩咐就是"


def doorbell(name: str, at: datetime) -> str:
    return f"🔔 *门口有人按铃*\n{name}，{at:%H:%M}"


def weekly(since: date, until: date, counts: dict[str, int], issues: Sequence[str], hidden: int, feedback: Sequence[str]) -> str:
    """`issues`: what was not done, as said; `hidden`: how many more come from private chats of others."""
    done = counts.get("done", 0)
    head = f"📊 *这一周，我办的事*\n{since.month}月{since.day}日 – {until.month}月{until.day}日"
    numbers = [f"✅ 办好了 {done} 件"]
    numbers += [f"❌ 没办成 {n} 件"] if (n := counts.get("not_done", 0)) else []
    numbers += [f"🙅 还不会做 {n} 件"] if (n := counts.get("cannot", 0)) else []
    numbers += [f"❓ 等回答 {n} 件"] if (n := counts.get("asked", 0)) else []
    out = [head, "\n".join(numbers)]
    if issues or hidden:
        lines = [f"{n}. {text}" for n, text in enumerate(issues, 1)]
        lines += [f"🔒 家人私聊里还有 {hidden} 件，内容不公开"] if hidden else []
        out.append("*没办好的这几件*\n" + "\n".join(lines))
    if feedback:
        out.append("💬 *收到的反馈*\n" + "\n".join(f"{n}. {text}" for n, text in enumerate(feedback, 1)))
    out.append("做得不够的地方，您尽管直说 🍵" if done else "这一周没办成什么。有事，叫一声就是 🍵")
    return "\n\n".join(out)


def nightly(items: Sequence[str]) -> str:
    return "🌙 *睡前，看一眼这几件*\n" + "\n".join(f"{n}. {text}" for n, text in enumerate(items, 1)) + "\n\n不急，明天再办也行。早点歇着 🍵"


def bill(kind: str, title: str, amount: str, due: date | None, days_left: int | None = None, unsure: Sequence[str] = ()) -> str:
    """`kind`: before, overdue, failed, note (a payment that failed for a bill already settled) or unreadable."""
    money = [f"💰 RM{amount}"] if amount else [] if "金额" in unsure else ["💰 金额我看不准，劳您看一下邮件"]
    if kind == "note":
        return f"❌ *{title}：有一次付款没有成功*\n得空看一下邮件"
    if kind == "failed":
        return "\n".join([f"❌ *{title}：付款没有成功*", *money, *([f"📅 {day_zh(due)} 前要付"] if due else []), "再付一次就好，别放着"])
    if kind == "overdue":
        return "\n".join([f"🔴 *{title}：过期了*", *money, *([f"📅 本来 {day_zh(due)} 前要付"] if due else []), "尽早付掉，省得挂心"])
    if kind == "unreadable":
        last = [f"📅 {day_zh(due)} 前付"] if due else []
        return "\n".join([f"🧾 *{title}：来了新账单*", *money, *last, f"🤔 {'和'.join(unsure)}我看不清楚，劳您看一下邮件"])
    left = f"还有 {days_left} 天" if days_left else "就是今天"
    word = {0: "今天就付掉吧，别拖过去 🔴", 1: "明天到期。今天付掉，睡得也安稳"}.get(days_left or 0) or (
        "这几天找个时间付了吧" if (days_left or 0) <= 3 else "不急，心里先有个数"
    )
    return "\n".join([f"🧾 *{title}*", *money, *([f"📅 {day_zh(due)} 前付，{left}"] if due else []), word])


def room_back(name: str) -> str:
    return f"🔑 {name}开您房间设备的时间到了，我已经收回来了。"
