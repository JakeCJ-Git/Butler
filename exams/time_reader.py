"""How often the real model fills in the time form right. Needs Ollama; not part of the automatic tests.

python -m exams.time_reader [base_url] [model]
"""

from __future__ import annotations

import sys
import time
from datetime import datetime
from typing import Any

from butler.agent_core import CONTEXT_TOKENS, LocalModel
from butler.time_reader import TimeReader

NOW = datetime(2026, 12, 22, 11, 37)  # a Tuesday
DENTIST = (datetime(2026, 12, 23, 15), datetime(2026, 12, 23, 16))
RUN = (datetime(2026, 12, 24, 7), datetime(2026, 12, 24, 8))
PILL = (datetime(2026, 12, 23, 8), None)

# what was said | first day and hour | last one | repeat; days alone when no hour was said
CASES: dict[str, list[tuple[Any, ...]]] = {
    "reminder": [
        ("一个半钟后提醒我收衣服", None, "12-22 13:07"),
        ("过十五分钟叫我", None, "12-22 11:52"),
        ("一刻钟以后叫我关火", None, "12-22 11:52"),
        ("等半个钟提醒我", None, "12-22 12:07"),
        ("satu jam lagi ingatkan saya angkat baju", None, "12-22 12:37"),
        ("remind me to take the clothes in one hour later", None, "12-22 12:37"),
        ("one and a half hours later remind me to call mum", None, "12-22 13:07"),
        ("satu jam后提醒我收衣服", None, "12-22 12:37"),
        ("setengah jam lagi ingatkan saya minum air", None, "12-22 12:07"),
        ("half an hour后叫我起床", None, "12-22 12:07"),
        ("两小时十五分钟之后提醒我", None, "12-22 13:52"),
        ("十二个半小时后提醒我吃药", None, "12-23 00:07"),
        ("三天后下午三点提醒我开会", None, "12-25 15:00"),
        ("一个星期后早上八点提醒我交电费", None, "12-29 08:00"),
        ("一个月后早上九点提醒我续保", None, "01-22 09:00"),
        ("esok pukul 8 pagi ingatkan saya bayar bil", None, "12-23 08:00"),
        ("明天早上七点半叫我", None, "12-23 07:30"),
        ("后天晚上八点提醒我", None, "12-24 20:00"),
        ("tomorrow 9am remind me to call the bank", None, "12-23 09:00"),
        ("remind me next Friday 3pm to see the dentist", None, "01-01 15:00"),
        ("下星期三下午四点提醒我", None, "12-30 16:00"),
        ("星期六早上十点提醒我", None, "12-26 10:00"),
        ("1月15号下午两点提醒我", None, "01-15 14:00"),
        ("今晚九点提醒我倒垃圾", None, "12-22 21:00"),
        ("lagi 45 minit ingatkan saya", None, "12-22 12:22"),
        ("dua hari lagi pukul 5 petang ingatkan saya", None, "12-24 17:00"),
        ("大后天中午十二点提醒我", None, "12-25 12:00"),
        ("三个钟头后提醒我", None, "12-22 14:37"),
        ("十点半提醒我睡觉", None, "12-22 22:30"),
        ("in 90 mins remind me to turn off the oven", None, "12-22 13:07"),
        ("setiap hari pukul 8 pagi ingatkan saya makan ubat", None, "12-23 08:00", None, "daily"),
        ("every Monday 9am remind me to water the plants", None, "12-28 09:00", None, "weekly"),
        ("每个月5号提醒我交房租", None, "01-05", "01-05", "monthly"),
        ("每天早上八点提醒我量血压", None, "12-23 08:00", None, "daily"),
        ("lusa pukul 3 petang ingatkan saya", None, "12-24 15:00"),
        ("tonight 8pm remind me", None, "12-22 20:00"),
        ("minggu depan hari Rabu pukul 4 petang ingatkan saya", None, "12-30 16:00"),
        ("in three days remind me at noon", None, "12-25 12:00"),
        ("九点一刻提醒我", None, "12-22 21:15"),
        ("jam 7 malam ini ingatkan saya masak", None, "12-22 19:00"),
        ("今晚12点提醒我睡觉", None, "12-23 00:00"),
        ("明晚十二点半提醒我关灯", None, "12-24 00:30"),
        ("中午12点半提醒我吃饭", None, "12-22 12:30"),
        ("三点提醒我接妈妈", None, "12-22 15:00"),
        ("明天三点提醒我接妈妈", None, "12-23 15:00"),
        ("今晚九点开会，提前十分钟提醒我", None, "12-22 20:50"),
        ("每个星期五晚上七点提醒我倒垃圾", None, "12-25 19:00", None, "weekly"),
        ("圣诞节早上十点提醒我", None, "12-25 10:00"),
        ("提醒我交水费", None, None),
        ("remind me to buy milk", None, None),
        ("二十五分钟后叫我关火", None, "12-22 12:02"),
        ("两个半小时之后提醒我拿衣服", None, "12-22 14:07"),
        ("lagi sepuluh minit ingatkan saya tutup api", None, "12-22 11:47"),
        ("in two hours remind me to call dad", None, "12-22 13:37"),
        ("五天后早上十点提醒我还书", None, "12-27 10:00"),
        ("两个星期后下午三点提醒我复诊", None, "01-05 15:00"),
        ("明晚八点半提醒我看直播", None, "12-23 20:30"),
        ("后天中午十二点叫我", None, "12-24 12:00"),
        ("lusa pukul 9 pagi ingatkan saya bayar sewa", None, "12-24 09:00"),
        ("esok petang pukul 6 ingatkan saya siram pokok", None, "12-23 18:00"),
        ("day after tomorrow 7am wake me up", None, "12-24 07:00"),
        ("星期天早上八点叫我起床", None, "12-27 08:00"),
        ("下星期一下午五点提醒我交报告", None, "12-28 17:00"),
        ("next Thursday 11am remind me to pay rent", None, "12-31 11:00"),
        ("hari Sabtu pukul 2 petang ingatkan saya", None, "12-26 14:00"),
        ("12月30号晚上七点提醒我", None, "12-30 19:00"),
        ("2月14号早上九点提醒我买花", None, "02-14 09:00"),
        ("28号下午四点提醒我", None, "12-28 16:00"),
        ("每天晚上十点提醒我锁门", None, "12-22 22:00", None, "daily"),
        ("every Sunday 8pm remind me to take out the bin", None, "12-27 20:00", None, "weekly"),
        ("setiap Isnin pukul 7 pagi ingatkan saya", None, "12-28 07:00", None, "weekly"),
        ("每个月20号早上九点提醒我交卡费", None, "01-20 09:00", None, "monthly"),
        ("两点提醒我拿包裹", None, "12-22 14:00"),
        ("今晚十二点提醒我关电脑", None, "12-23 00:00"),
        ("下午四点要出门，提前半个小时提醒我", None, "12-22 15:30"),
        ("提醒我洗车", None, None),
        ("ingatkan saya beli roti", None, None),
        ("四十分钟后提醒我收衣服", None, "12-22 12:17"),
        ("remind me in an hour to take the cake out", None, "12-22 12:37"),
        ("dua jam setengah lagi ingatkan saya ambil anak", None, "12-22 14:07"),
        ("六点半提醒我喂狗", None, "12-22 18:30"),
        ("esok tengah hari ingatkan saya makan", None, "12-23 12:00"),
        ("lusa malam pukul 8 ingatkan saya call mak", None, "12-24 20:00"),
        ("remind me on Saturday at 5pm to wash the car", None, "12-26 17:00"),
        ("下个星期五早上十一点提醒我去银行", None, "01-01 11:00"),
        ("setiap malam pukul 11 ingatkan saya kunci pintu", None, "12-22 23:00", None, "daily"),
        ("every month on the 3rd at 10am remind me to pay the loan", None, "01-03 10:00", None, "monthly"),
        ("明天 5pm remind me 拿包裹", None, "12-23 17:00"),
        ("今天傍晚六点提醒我浇花", None, "12-22 18:00"),
        ("凌晨两点提醒我看球", None, "12-23 02:00"),
        ("十天后早上九点提醒我换滤网", None, "01-01 09:00"),
        ("in 2 weeks at 3pm remind me to see the doctor", None, "01-05 15:00"),
        ("今晚八点有饭局，提前一个小时叫我", None, "12-22 19:00"),
        ("meeting at 4pm, remind me 15 minutes before", None, "12-22 15:45"),
        ("关灯，然后十五分钟后提醒我关水", None, "12-22 11:52"),
        ("跟我妈说我晚点回，晚上七点提醒我买菜", None, "12-22 19:00"),
        ("元旦早上八点提醒我升旗", None, "01-01 08:00"),
        ("每个星期三晚上九点提醒我倒垃圾", None, "12-23 21:00", None, "weekly"),
        ("提醒我拿药", None, None),
        ("tonight at 10 remind me to charge my phone", None, "12-22 22:00"),
        ("早上八点提醒我量血压", None, "12-23 08:00"),
        ("八点提醒我看新闻", None, "12-22 20:00"),
        ("十二点提醒我吃饭", None, "12-22 12:00"),
        ("明天六点叫我起床", None, "12-23 06:00"),
        ("lusa pagi pukul 10 ingatkan saya pergi bank", None, "12-24 10:00"),
        ("setiap Selasa pukul 9 malam ingatkan saya buang sampah", None, "12-22 21:00", None, "weekly"),
        ("tiga hari lagi pukul 2 petang ingatkan saya servis kereta", None, "12-25 14:00"),
        ("remind me at 7 to feed the cat", None, "12-22 19:00"),
        ("every weekday... no, every day at 6am wake me up", None, "12-23 06:00", None, "daily"),
        ("三个星期后早上十点提醒我剪头发", None, "01-12 10:00"),
        ("下个月10号下午三点提醒我交税", None, "01-10 15:00"),
        ("in 45 minutes tell me to turn off the oven", None, "12-22 12:22"),
        ("sejam lagi ingatkan saya telefon ayah", None, "12-22 12:37"),
        ("过两个钟叫我", None, "12-22 13:37"),
        ("今晚十一点半提醒我锁门", None, "12-22 23:30"),
        ("星期四晚上八点要开会，提早十五分钟提醒我", None, "12-24 19:45"),
        ("remind me to call the plumber", None, None),
        ("每年8月3号早上九点提醒我妈妈生日", None, "08-03 09:00", None, "yearly"),
        ("ingatkan 小芳 makan ubat pukul 8 malam", None, "12-22 20:00"),
        ("pukul 9 malam ingatkan saya kunci pintu", None, "12-22 21:00"),
        ("ingatkan dia bayar bil pukul 10 pagi", None, "12-23 10:00"),
        ("pukul 4 petang ingatkan saya ambil anak", None, "12-22 16:00"),
    ],
    "calendar": [
        ("明天下午三点到四点开会，加进日历", None, "12-23 15:00", "12-23 16:00"),
        ("星期六三点到五点打球，记进日历", None, "12-26 15:00", "12-26 17:00"),
        ("明天晚上十点到凌晨一点看球赛，加日历", None, "12-23 22:00", "12-24 01:00"),
        ("26号到28号去槟城，写进日历", None, "12-26", "12-28"),
        ("星期一全天请假，加进日历", None, "12-28", "12-28"),
        ("1月3号早上十点看医生，一个小时，加日历", None, "01-03 10:00", "01-03 11:00"),
        ("add dentist to calendar tomorrow 3pm to 4pm", None, "12-23 15:00", "12-23 16:00"),
        ("tambah mesyuarat esok pukul 10 pagi sampai 11 pagi dalam kalendar", None, "12-23 10:00", "12-23 11:00"),
        ("后天早上九点开会一个半小时，加日历", None, "12-24 09:00", "12-24 10:30"),
        ("后天早上十点到十二点上课", None, "12-24 10:00", "12-24 12:00"),
        ("星期天晚上六点吃饭两个小时", None, "12-27 18:00", "12-27 20:00"),
        ("28号到30号出差", None, "12-28", "12-30"),
        ("星期五请假一天", None, "12-25", "12-25"),
        ("meeting on Monday 2pm to 3pm", None, "12-28 14:00", "12-28 15:00"),
        ("mesyuarat lusa pukul 3 petang sampai 5 petang", None, "12-24 15:00", "12-24 17:00"),
        ("明天早上九点到十一点上课，记进日历", None, "12-23 09:00", "12-23 11:00"),
        ("下个星期二下午两点看牙，一个小时，加日历", None, "12-29 14:00", "12-29 15:00"),
        ("cuti dari 30 hingga 31 Disember, masukkan dalam kalendar", None, "12-30", "12-31"),
        ("dinner on Sunday 7pm to 9pm, add to calendar", None, "12-27 19:00", "12-27 21:00"),
        ("后天全天去吉隆坡，写进日历", None, "12-24", "12-24"),
        ("esok pukul 2 petang hingga 4 petang jumpa klien, masukkan kalendar", None, "12-23 14:00", "12-23 16:00"),
        ("星期六早上九点到十一点上课，加日历", None, "12-26 09:00", "12-26 11:00"),
        ("2月1号到5号去台湾，记进日历", None, "02-01", "02-05"),
        ("Friday 8pm movie for 2 hours, add to calendar", None, "12-25 20:00", "12-25 22:00"),
    ],
    "look": [
        ("我下个星期有什么安排", None, "12-28", "01-03"),
        ("这个周末有什么活动", None, "12-26", "12-27"),
        ("明天有什么安排", None, "12-23", "12-23"),
        ("what's on my calendar next week", None, "12-28", "01-03"),
        ("今天有什么事", None, "12-22", "12-22"),
        ("这个月还有什么安排", None, "12-01", "12-31"),
        ("26号有什么安排", None, "12-26", "12-26"),
        ("后天有什么行程", None, "12-24", "12-24"),
        ("下个星期忙不忙", None, "12-28", "01-03"),
        ("am I free this weekend", None, "12-26", "12-27"),
        ("星期五有什么事", None, "12-25", "12-25"),
        ("minggu depan ada apa", None, "12-28", "01-03"),
        ("下个月有什么安排", None, "01-01", "01-31"),
        ("what do I have on Friday", None, "12-25", "12-25"),
        ("esok ada apa", None, "12-23", "12-23"),
        ("大后天有事吗", None, "12-25", "12-25"),
        ("这个星期有什么安排", None, "12-21", "12-27"),
        ("minggu ini ada apa", None, "12-21", "12-27"),
        ("下个周末有空吗", None, "01-02", "01-03"),
        ("jadual saya hari Khamis", None, "12-24", "12-24"),
        ("what's happening next month", None, "01-01", "01-31"),
    ],
    "move_reminder": [
        ("吃药的提醒推迟一个小时", PILL, "12-23 09:00"),
        ("吃药改成早上九点", PILL, "12-23 09:00"),
        ("吃药提前十分钟", PILL, "12-23 07:50"),
        ("吃药改到后天", PILL, "12-24 08:00"),
        ("吃药改成下午三点", PILL, "12-23 15:00"),
        ("推后二十分钟", PILL, "12-23 08:20"),
        ("提早半个小时", PILL, "12-23 07:30"),
        ("改到晚上九点", PILL, "12-23 21:00"),
        ("改到星期六", PILL, "12-26 08:00"),
        ("tukar ke pukul 10 pagi", PILL, "12-23 10:00"),
        ("change it to 10pm", PILL, "12-23 22:00"),
        ("往后推三天", PILL, "12-26 08:00"),
        ("提前半个钟", PILL, "12-23 07:30"),
        ("改到九点", PILL, "12-23 09:00"),
        ("awalkan 15 minit", PILL, "12-23 07:45"),
    ],
    "move_calendar": [
        ("看牙医改到五点", DENTIST, "12-23 17:00", "12-23 18:00"),
        ("看牙医改到星期四", DENTIST, "12-24 15:00", "12-24 16:00"),
        ("看牙医推迟半小时", DENTIST, "12-23 15:30", "12-23 16:30"),
        ("看牙医提前一个小时", DENTIST, "12-23 14:00", "12-23 15:00"),
        ("看牙医改到早上九点", DENTIST, "12-23 09:00", "12-23 10:00"),
        ("move the dentist to Thursday 2pm", DENTIST, "12-24 14:00", "12-24 15:00"),
        ("看牙医往后推两天", DENTIST, "12-25 15:00", "12-25 16:00"),
        ("看牙医改成一个半小时", DENTIST, "12-23 15:00", "12-23 16:30"),
        ("看牙医改到下星期三下午四点", DENTIST, "12-30 16:00", "12-30 17:00"),
        ("改到四点半", DENTIST, "12-23 16:30", "12-23 17:30"),
        ("往后推一个小时", DENTIST, "12-23 16:00", "12-23 17:00"),
        ("改到星期五下午两点", DENTIST, "12-25 14:00", "12-25 15:00"),
        ("提前二十分钟", RUN, "12-24 06:40", "12-24 07:40"),
        ("改成早上六点", RUN, "12-24 06:00", "12-24 07:00"),
        ("推后一天", RUN, "12-25 07:00", "12-25 08:00"),
        ("make it 5pm", DENTIST, "12-23 17:00", "12-23 18:00"),
        ("延长到两个小时", DENTIST, "12-23 15:00", "12-23 17:00"),
        ("改到下午两点", DENTIST, "12-23 14:00", "12-23 15:00"),
        ("换去星期五", DENTIST, "12-25 15:00", "12-25 16:00"),
        ("tukar ke pukul 8 pagi", RUN, "12-24 08:00", "12-24 09:00"),
        ("推迟四十五分钟", RUN, "12-24 07:45", "12-24 08:45"),
        ("改成三点半到五点", DENTIST, "12-23 15:30", "12-23 17:00"),
        ("make it one hour earlier", DENTIST, "12-23 14:00", "12-23 15:00"),
        ("改到大后天", RUN, "12-25 07:00", "12-25 08:00"),
        ("缩短到半个小时", DENTIST, "12-23 15:00", "12-23 15:30"),
        ("改到四点", DENTIST, "12-23 16:00", "12-23 17:00"),
        ("tukar ke hari Jumaat", DENTIST, "12-25 15:00", "12-25 16:00"),
        ("延后一个半小时", DENTIST, "12-23 16:30", "12-23 17:30"),
        ("push it back two days", RUN, "12-26 07:00", "12-26 08:00"),
        ("改到29号早上十点", DENTIST, "12-29 10:00", "12-29 11:00"),
    ],
}


def main() -> None:
    base_url, model = (sys.argv[1:] + ["http://127.0.0.1:11434", "butler-text:4b"][len(sys.argv) - 1:])[:2]
    reader = TimeReader(LocalModel(model=model, base_url=base_url, num_ctx=CONTEXT_TOKENS, keep_alive="30m").fill)
    right = total = 0
    started = time.monotonic()
    for kind, cases in CASES.items():
        good = 0
        for said, old, *want in cases:
            got = reader.read(kind.removeprefix("move_"), said, NOW, old)
            shown: tuple[Any, ...] = (None,)
            if got:
                days = "%m-%d" if got.whole_days else "%m-%d %H:%M"
                shown = (got.start.strftime(days), got.end.strftime(days) if got.end else None, got.repeat["freq"] if got.repeat else None)
            ok = tuple([*shown, None, None][:3]) == tuple([*want, None, None][:3])
            good += ok
            if not ok:
                print(f"  {kind}: {said} -> {shown}, not {tuple(want)}")
        print(f"{kind}: {good} of {len(cases)}")
        right, total = right + good, total + len(cases)
    print(f"all: {right} of {total}, {(time.monotonic() - started) / total:.2f} s each")


if __name__ == "__main__":
    main()
